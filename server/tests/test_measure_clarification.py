"""Exercise typed clarification, persistence and publication without provider calls."""
import copy
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from fastapi import HTTPException

from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from unittest.mock import patch

from app.api.v1.chat import process_chat_message
from app.api.v1.projects import get_pending_clarification, list_saved_analyses
from app.models.chat import ChatRequest, ClarificationSelection, DBChatHistory
from app.models.project import DBProject
from app.services.analysis_context import load_context
from app.storage.sqlite.session import Base
from test_catalog_neutrality import Offline


class MeasureClarificationTest(Offline):
    def setUp(self):
        super().setUp()
        self.engine = create_engine('sqlite:///' + str(self.root / 'history.db'))
        self.addCleanup(self.engine.dispose)
        Base.metadata.create_all(self.engine)
        with Session(self.engine) as db:
            db.add(DBProject(id='test', name='Test'))
            db.commit()
        self.ledger = self.root / 'ledger.sqlite'
        with sqlite3.connect(self.ledger) as db:
            db.executescript("""
                CREATE TABLE contracts(ref INTEGER PRIMARY KEY, district TEXT, quoted REAL, signed TEXT);
                CREATE TABLE deposits(id INTEGER PRIMARY KEY, contract INTEGER REFERENCES contracts(ref),
                                      accepted REAL, lodged TEXT);
                INSERT INTO contracts VALUES (1, 'A', 100, '2025-01-03'), (2, 'B', 130, '2025-01-03'),
                                             (3, 'B', 40, '2025-01-03');
                INSERT INTO deposits VALUES (1, 1, 30, '2025-02-01'), (2, 1, 30, '2025-02-01'),
                                            (3, 2, 25, '2025-02-01'), (4, 2, 10, '2024-02-01');
            """)
        self.contracts = 'ledger.sqlite::contracts'
        self.deposits = 'ledger.sqlite::deposits'
        self.join = dict(from_table=self.deposits, from_column='contract',
                         to_table=self.contracts, to_column='ref')
        for name, columns in [(self.contracts, ['ref', 'district', 'quoted', 'signed']),
                              (self.deposits, ['id', 'contract', 'accepted', 'lodged'])]:
            self.profiles[name] = {'columns': columns, 'documented_semantics': {
                'grain': 'one ' + name.split('::')[1], 'units': {'quoted': 'CAD', 'accepted': 'CAD'}}}
        self.catalog = {'tables': self.profiles, 'relationships': [self.join]}

    def send(self, draft, message='Report 2025 volume by district in a table and chart.'):
        # Each turn opens a fresh session against the same persisted project.
        with Session(self.engine) as db, patch('app.llm.client.OllamaClient.call_model',
                                               return_value=json.dumps(draft)) as model:
            result, _ = process_chat_message(ChatRequest(project_id='test', dataset_id=self.contracts,
                                                         message=message,authorized_analysis=draft.get('analysis_plan')),
                                             db, lambda *_: None)
        model.assert_called_once()
        return result

    def choice_plan(self, field, date, source):
        return {
            'source': source, 'chart_scope': {'preference': 'required'},
            'presentation': {'table_requested': True},
            'outputs': [{'kind': 'aggregation', 'parameters': {
                'group_by': ['district'],
                'filters': [dict(column=date, operator=op, value=day, value_type='date', date_part='date')
                            for op, day in [('>=', '2025-01-01'), ('<', '2026-01-01')]],
                'measures': [dict(id='value', column=field, operation='sum', unit='CAD', label='Value')],
            }}],
        }

    def open_choice(self, qualified=False, action='clarify', omit_units=False):
        draft = {'intent': 'SIMPLE', 'context_action': action, 'clarification_options': {
            'quoted': self.choice_plan('quoted', 'signed', {'tables': [self.contracts]}),
            'accepted': self.choice_plan('accepted', 'lodged', {'tables': [self.contracts, self.deposits],
                                                                'join_keys': [self.join]}),
        }}
        if omit_units:
            for choice in draft['clarification_options'].values():
                del choice['outputs'][0]['parameters']['measures'][0]['unit']
        if qualified:
            reference = self.deposits + '.accepted'
            option = draft['clarification_options'].pop('accepted')
            draft['clarification_options'][reference] = option
            option['outputs'][0]['parameters']['measures'][0]['column'] = reference
        return self.send(draft)

    def reply(self, **reply):
        return self.send({'intent': 'SIMPLE', 'context_action': 'clarify', 'clarification_reply': reply},
                         reply.get('invalid_field', 'Deposits actually accepted.'))

    def state(self):
        with Session(self.engine) as db:
            return load_context(db, 'test').get('unresolved_request', {}).get('measure_choice')

    def assert_accepted_report(self, result, locked_output):
        self.assertEqual(result['analysis_status'], 'complete', result['content'])
        package = result['analysis_package']
        table, = package['tables']
        self.assertEqual(table['id'], locked_output['id'])
        self.assertEqual(set(table['source']['tables']), {self.contracts, self.deposits})
        self.assertEqual(table['source']['join_keys'], [self.join])
        self.assertEqual(table['parameters'], locked_output['parameters'])
        self.assertEqual(table['result']['units'], {'Value': 'CAD'})
        with sqlite3.connect(self.ledger) as db:
            expected = db.execute("""
                SELECT district, SUM(accepted) FROM deposits JOIN contracts ON contract=ref
                WHERE lodged >= '2025-01-01' AND lodged < '2026-01-01' GROUP BY district ORDER BY district
            """).fetchall()
        self.assertEqual([(r['district'], r['Value']) for r in table['result']['data']], expected)
        self.assertEqual(package['charts'][0]['table_id'], table['id'])
        with Session(self.engine) as db:
            saved, = list_saved_analyses('test', db)
        self.assertEqual(saved['analysisPackage'], package)
        self.assertIsNone(self.state())

    def select(self, clarification_id, option_id='accepted', project_id='test', emit=lambda _: None):
        with Session(self.engine) as db:
            request = ClarificationSelection(project_id=project_id, clarification_id=clarification_id,
                                             option_id=option_id)
            return process_chat_message(request, db, emit)[0]

    def confirm_reply(self):
        proposal = self.reply(choice='accepted')
        self.assertEqual(proposal['analysis_status'], 'clarification')
        self.assertIn('lodged', proposal['content'])
        self.assertNotIn('calculation', proposal)
        return self.select(proposal['id'], 'run_report')

    def test_click_restores_public_choices_and_runs_original_report_without_models(self):
        first = self.open_choice(qualified=True, omit_units=True)
        with Session(self.engine) as db:
            pending = get_pending_clarification('test', db)
        self.assertEqual(pending['clarification'], first['clarification'])
        self.assertEqual(pending['clarification']['options'], [
            {'id': 'quoted', 'label': 'quoted'}, {'id': 'accepted', 'label': 'accepted'}])
        locked_output = self.state()['options']['accepted']['outputs'][0]
        measure = locked_output['parameters']['measures'][0]
        self.assertNotIn('unit', measure)
        measure.update(column='accepted', unit='CAD')
        with patch('app.api.v1.chat.QueryPlanner.plan_query') as planner, patch('app.api.v1.chat.Agent.run') as agent:
            result = self.select(pending['id'])
        planner.assert_not_called()
        agent.assert_not_called()
        self.assertEqual(result['question'], first['question'])
        self.assert_accepted_report(result, locked_output)
        with Session(self.engine) as db:
            self.assertIsNone(get_pending_clarification('test', db))
        with self.assertRaises(HTTPException) as rejected:
            self.select(pending['id'])
        self.assertEqual(rejected.exception.status_code, 409)

    def test_unknown_cross_project_and_superseded_selections_do_not_calculate(self):
        first = self.open_choice()
        with Session(self.engine) as db:
            db.add(DBProject(id='other', name='Other'))
            db.commit()
        with patch('app.services.planned_analysis.run') as run, patch('app.api.v1.chat.QueryPlanner.plan_query') as planner:
            for project, option, code in [('other', 'accepted', 409), ('test', 'unknown', 400)]:
                with self.assertRaises(HTTPException) as rejected:
                    self.select(first['id'], option, project)
                self.assertEqual(rejected.exception.status_code, code)
        run.assert_not_called()
        planner.assert_not_called()
        successor = self.reply(invalid_field='phantom')
        self.assertEqual(successor['clarification']['id'], successor['id'])
        with self.assertRaises(HTTPException) as rejected:
            self.select(first['id'])
        self.assertEqual(rejected.exception.status_code, 409)
        with Session(self.engine) as db:
            self.assertEqual(list_saved_analyses('test', db), [])
            self.assertEqual(db.query(DBChatHistory).filter_by(project_id='other').count(), 0)

    def test_concurrent_selections_publish_only_one_report_and_user_turn(self):
        pending = self.open_choice()
        ready = Barrier(2, timeout=10)

        def race(option):
            def emit(stage):
                if stage == 'publishing':
                    ready.wait()
            try:
                return self.select(pending['id'], option, emit=emit)['analysis_status']
            except HTTPException as error:
                return error.status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(race, ['accepted', 'quoted']))
        self.assertCountEqual(outcomes, ['complete', 409])
        with Session(self.engine) as db:
            self.assertEqual(len(list_saved_analyses('test', db)), 1)
            self.assertEqual(db.query(DBChatHistory).filter_by(project_id='test').count(), 4)

    def test_stopped_selection_keeps_pending_choice_and_can_retry(self):
        from app.services.request_control import RequestControl, RequestStopped, current_request

        pending = self.open_choice()
        control = RequestControl(10)
        token = current_request.set(control)
        try:
            def stop(stage):
                if stage == 'publishing':
                    control.stop('cancelled')
            with self.assertRaises(RequestStopped):
                self.select(pending['id'], emit=stop)
        finally:
            current_request.reset(token)
        with Session(self.engine) as db:
            self.assertEqual(list_saved_analyses('test', db), [])
            self.assertEqual(get_pending_clarification('test', db)['id'], pending['id'])
        self.assertEqual(self.select(pending['id'])['analysis_status'], 'complete')

    def test_valid_correction_reuses_original_scope_after_reload(self):
        first = self.open_choice()
        self.assertEqual(first['analysis_status'], 'clarification')
        self.assertIn('`quoted`', first['content'])
        self.assertIn('`accepted`', first['content'])
        self.assertNotIn('calculation', first)
        state = self.state()
        self.assertEqual(state['prompts'], 1)
        self.assert_accepted_report(self.confirm_reply(), state['options']['accepted']['outputs'][0])

    def test_provider_failure_leaves_the_choice_available(self):
        self.open_choice()
        state = self.state()
        with Session(self.engine) as db, patch('app.llm.client.OllamaClient.call_model',
                                               side_effect=RuntimeError('Provider unavailable')):
            result, _ = process_chat_message(ChatRequest(project_id='test', dataset_id=self.contracts,
                                                         message='Use accepted deposits.'), db, lambda *_: None)
        self.assertNotIn('results', result)
        self.assertEqual(self.state(), state)
        self.assert_accepted_report(self.confirm_reply(), state['options']['accepted']['outputs'][0])

    def test_limit_stops_reasking_but_later_valid_reply_runs(self):
        self.open_choice()
        first_invalid = self.reply(invalid_field='phantom')
        self.assertIn('phantom', first_invalid['content'])
        self.assertIn('?', first_invalid['content'])
        self.assertEqual(self.state()['prompts'], 2)
        for fields in [{'invalid_field': 'fiction'}, {'choice': 'nonexistent'}, {}]:
            result = self.reply(**fields)
            self.assertNotIn('?', result['content'])
            self.assertIn('`accepted`', result['content'])
            self.assertNotIn('analysis_package', result)
            self.assertEqual(self.state()['prompts'], 2)
        self.assertNotIn('?', self.open_choice()['content'])
        self.assertEqual(self.state()['prompts'], 2)
        locked_output = self.state()['options']['accepted']['outputs'][0]
        self.assert_accepted_report(self.confirm_reply(), locked_output)

    def test_choice_accepts_the_executor_owned_qualified_reference(self):
        result = self.open_choice(qualified=True)
        self.assertEqual(result['analysis_status'], 'clarification', result['content'])
        locked_output = self.state()['options']['accepted']['outputs'][0]
        locked_measure, = locked_output['parameters']['measures']
        self.assertEqual(locked_measure['column'], self.deposits + '.accepted')
        locked_measure['column'] = 'accepted'
        self.assert_accepted_report(self.confirm_reply(), locked_output)

    def test_standalone_result_clears_pending_choice(self):
        self.open_choice()
        self.reply(invalid_field='phantom')
        plan = self.choice_plan('quoted', 'signed', {'tables': [self.contracts]})
        result = self.send({'intent': 'SIMPLE', 'analysis_plan': plan}, 'Independently sum quoted CAD by district.')
        self.assertEqual(result['analysis_status'], 'complete')
        self.assertIsNone(self.state())
        self.open_choice()
        self.assertEqual(self.state()['prompts'], 1)
        self.reply(invalid_field='phantom')
        self.open_choice(action='standalone')
        self.assertEqual(self.state()['prompts'], 1)

    def test_duplicate_anonymous_output_reopens_once_but_distinct_output_survives(self):
        plan = self.choice_plan('accepted', 'lodged', {'tables': [self.deposits]})
        output = plan['outputs'][0]
        del output['parameters']['group_by']
        output['parameters']['measures'] = [
            dict(id='receipts', column='id', operation='count', label='Receipts'),
            dict(id='contracts', column='contract', operation='count_distinct', label='Contracts'),
        ]
        plan['chart_scope']['preference'] = 'disabled'
        plan['outputs'].append(copy.deepcopy(output))
        result = self.send({'intent': 'SIMPLE', 'analysis_plan': plan})
        package = result['analysis_package']
        table, = package['tables']
        self.assertEqual(table['result']['data'], [{'Receipts': 3, 'Contracts': 2}])
        with Session(self.engine) as db:
            saved, = list_saved_analyses('test', db)
        self.assertEqual(saved['analysisPackage'], package)
        plan['outputs'][1]['parameters']['measures'] = [dict(
            id='independent', column='accepted', operation='sum', label='Total CAD', unit='CAD')]
        result = self.send({'intent': 'SIMPLE', 'analysis_plan': plan})
        self.assertEqual(len(result['analysis_package']['tables']), 2)

    def test_unsupported_is_distinct_from_malformed_join(self):
        message = 'Show billed and received totals together, including contracts with no deposits.'
        result = self.send({'intent': 'SIMPLE',
                            'unsupported_reason': 'The current join cannot total both sources separately and retain unmatched contracts.'},
                           message)
        self.assertEqual(result['analysis_status'], 'unsupported')
        self.assertNotIn('analysis_package', result)
        mixed = self.choice_plan('accepted', 'lodged', {
            'tables': [self.contracts, self.deposits], 'join_keys': [self.join]})
        mixed['outputs'][0]['parameters']['measures'].append(dict(
            id='quoted', column='quoted', operation='sum', label='Quoted CAD', unit='CAD'))
        result = self.send({'intent': 'SIMPLE', 'analysis_plan': mixed}, message)
        self.assertEqual(result['analysis_status'], 'unsupported')
        self.assertIn('separately', result['content'])
        self.assertIn('unmatched', result['content'])
        self.assertNotIn('analysis_package', result)
        plan = self.choice_plan('accepted', 'lodged', {'tables': [self.contracts], 'join_keys': [self.join]})
        result = self.send({'intent': 'SIMPLE', 'analysis_plan': plan}, message)
        self.assertEqual(result['analysis_status'], 'incomplete')
        self.assertIn('No calculation ran because the plan failed validation', result['content'])
        self.assertNotIn('unsupported', result)
