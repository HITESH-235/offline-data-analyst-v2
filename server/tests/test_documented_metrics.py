"""Normal ASGI chat with independent SQLite controls and mocked planner replies."""
from contextlib import closing
from copy import deepcopy
import json
import sqlite3
from unittest.mock import patch

from app.core.config import settings
from test_dataset_context import DatasetContextRoutes


class DocumentedMetricsTest(DatasetContextRoutes):
    def setUp(self):
        super().setUp()
        self.work_path = self.root / 'workshop.sqlite'
        with closing(sqlite3.connect(self.work_path)) as db, db:
            db.executescript("""
                CREATE TABLE cells(place TEXT, revenue INTEGER, net INTEGER, year INTEGER);
                INSERT INTO cells VALUES ('Aster',70,11,2025),('Birch',40,16,2025),('Cedar',10,3,2024);
                CREATE TABLE audit_notes(remark TEXT);
            """)
        self.dispatch_path = self.root / 'dispatch.sqlite'
        with closing(sqlite3.connect(self.dispatch_path)) as db, db:
            db.executescript("""
                CREATE TABLE sections(code INTEGER PRIMARY KEY, district TEXT);
                CREATE TABLE dispatch(loc INTEGER REFERENCES sections(code), payout INTEGER, gross INTEGER);
                INSERT INTO sections VALUES (1,'Ridge'),(2,'Delta');
                INSERT INTO dispatch VALUES (1,17,40),(2,31,50),(1,17,30);
            """)
        self.work = self.upload('first', self.work_path)
        self.dispatch = self.upload('first', self.dispatch_path)
        self.work_table = self.work['id'] + '::cells'
        self.dispatch_table = self.dispatch['id'] + '::dispatch'
        self.sections = self.dispatch['id'] + '::sections'
        self.revision = self.replace('first', self.work, self.work_doc())
        self.dispatch_revision = self.replace('first', self.dispatch, self.dispatch_doc())

    def category_fixture(self, *, ranked=False):
        path = self.root / 'observations.sqlite'
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript("""
                CREATE TABLE categories(id INTEGER PRIMARY KEY, category TEXT UNIQUE);
                CREATE TABLE readings(id INTEGER PRIMARY KEY, category_id INTEGER REFERENCES categories(id),
                                      amount INTEGER, accepted INTEGER);
            """)
            db.executemany('INSERT INTO categories VALUES (?, ?)',
                           [(i, f"Category {i:02}") for i in range(1, 26)])
            db.executemany('INSERT INTO readings VALUES (?, ?, ?, ?)',
                           [(i, i, i * 2, 1) for i in range(1, 26)] + [(26, 1, 1000, 0)])
            expected = db.execute(
                """SELECT c.category, SUM(r.amount) FROM readings r JOIN categories c
                   ON r.category_id=c.id WHERE r.accepted=1 GROUP BY c.category
                   ORDER BY SUM(r.amount) DESC""").fetchall()
        upload = self.upload('first', path)
        filters = [{'column': 'accepted', 'operator': '==', 'value': 1, 'value_type': 'number'}]
        metric = self.metric('readings', 'amount', 'Included readings', ['usage'], 'Usage')
        metric['required_filters'] = filters
        self.replace('first', upload, {'version': 1, 'metrics': {'usage': metric}})
        readings, categories = [f"{upload['id']}::{name}" for name in ('readings', 'categories')]
        draft = self.draft('amount', readings, groups=['category'], filters=filters, chart='required')
        plan = draft['analysis_plan']
        plan['source'] = {'tables': [readings, categories], 'join_keys': [{
            'from_table': readings, 'from_column': 'category_id', 'to_table': categories, 'to_column': 'id'}]}
        plan['chart_scope']['top_n'] = 5
        if ranked:
            plan['outputs'][0]['parameters'].update(limit=20, sort_by='value', ascending=False)
        return upload, draft, expected

    def test_all_categories_publish_and_reopen_independent_of_chart_top_n(self):
        upload, draft, expected = self.category_fixture()
        _, pending = self.send_metric('Show usage by category with a chart.', draft, upload=upload)
        result = self.choose(pending, 'run_report')['result']
        self.assertEqual(result['analysis_status'], 'complete', result)
        self.assertEqual(sorted([tuple(row.values()) for row in result['results']['data']]), sorted(expected))
        self.assertEqual(len(expected), 25)
        self.assertIsNone(result['results']['result_scope']['limit'])
        self.assertEqual(result['analysis_package']['chart_scope']['top_n'], 5)
        self.assertTrue(result['analysis_package']['charts'])
        self.assertEqual(self.saved()[0]['result'], result['results'])

    def test_explicit_top_twenty_requires_disclosed_limit_and_reports_five_omissions(self):
        upload, draft, expected = self.category_fixture(ranked=True)
        _, pending = self.send_metric('Show usage by category, top 20 by usage, with a chart.', draft, upload=upload)
        self.assertIn('Keep at most **20 groups**', pending['content'])
        self.assertIn('sorted by Usage (descending)', pending['content'])
        self.assertEqual(self.saved(), [])
        result = self.choose(pending, 'run_limited_report')['result']
        self.assertEqual(result['analysis_status'], 'complete', result)
        self.assertEqual([tuple(row.values()) for row in result['results']['data']], expected[:20])
        self.assertIn('**5 groups omitted**', result['content'])
        saved, = self.saved()
        self.assertEqual(saved['result'], result['results'])
        self.assertIn('**5 groups omitted**', saved['content'])

    def test_unrequested_limit_and_sort_cannot_publish_through_generic_approval(self):
        upload, draft, _ = self.category_fixture(ranked=True)
        question = 'Show usage by category with a chart.'
        with patch('app.services.planned_analysis.run') as run:
            _, pending = self.send_metric(question, draft, upload=upload)
            self.assertEqual(pending['analysis_status'], 'clarification')
            self.assertNotIn('results', pending)
            self.assertEqual([o['id'] for o in pending['clarification']['options']], ['run_limited_report'])
            generic = {'project_id': 'first', 'clarification_id': pending['id'], 'option_id': 'run_report'}
            status, events = self.request('POST', '/chat/clarification/stream', generic)
            self.assertEqual(status, 200)
            self.assertIn('not part of the pending clarification', json.dumps(events))
            # A historical generic button may still be present in a reopened chat.
            from app.services.publication_scope import proposal
            def old_proposal(plan, question, selected):
                _, state = proposal(plan, question, selected)
                state['options'] = {'run_report': plan}
                state['labels'] = {'run_report': 'Confirm and run report'}
                return 'Confirm the scope.', state
            with patch('app.services.publication_scope.proposal', side_effect=old_proposal):
                _, legacy = self.send_metric(question, draft, upload=upload)
            declined = self.choose(legacy, 'run_report')['result']
            self.assertEqual(declined['analysis_status'], 'clarification')
            self.assertEqual([o['id'] for o in declined['clarification']['options']], ['run_limited_report'])
            self.assertEqual(self.saved(), [])
        run.assert_not_called()

    def work_doc(self, unit='USD'):
        return {'version':1,'tables':{'cells':{'columns':{
            col:{'unit':self.claim(unit)} for col in ('net','revenue')}}},'metrics':{
                'net_proceeds':self.metric('cells','net','Proceeds after costs',['profit','proceeds']),
                'gross_proceeds':self.metric('cells','revenue','Proceeds before costs',['proceeds'], 'Gross proceeds'),
                'weighted_margin':{'table':'cells','aliases':['margin rate'],
                    'definition':self.claim('Weighted ratio across two aggregates'),
                    'unsupported_operation':'a weighted ratio over independently aggregated columns'},
            }}

    def dispatch_doc(self):
        return {'version':1,'tables':{'dispatch':{'columns':{'payout':{'unit':self.claim('EUR')}}}},
                'metrics':{'cleared_margin':self.metric('dispatch','payout','Cleared payout per dispatch',['profit'], 'Cleared margin')},
                'relationships':[{'from_table':'dispatch','to_table':'sections',
                    'column_pairs':[{'from_column':'loc','to_column':'code'}],
                    'meaning':self.claim('Section responsible for the dispatch')}]}

    def metric(self, table, column, definition, aliases, label='Profit'):
        return {'table':table,'definition':self.claim(definition),'aliases':aliases,
                'measure':{'id':'value','operation':'sum','column':column,'label':label}}

    def draft(self, column='net', table=None, *, filters=None, groups=None, chart='disabled', join=False):
        source={'tables':[table or self.work_table]}
        if join:
            source['tables'].append(self.sections)
            source['join_keys']=[{'from_table':source['tables'][0],'from_column':'loc',
                                  'to_table':self.sections,'to_column':'code'}]
        parameters={'measures':[{'column':column,'operation':'sum','id':'value','label':'Profit'}]}
        if filters:
            parameters['filters']=filters
        if groups:
            parameters['group_by']=groups
        return {'intent':'SIMPLE','analysis_plan':{'source':source,'outputs':[
            {'id':'result','kind':'aggregation','parameters':parameters}],
            'chart_scope':{'preference':chart}}}

    def send_metric(self, question, replies, *, upload=None, calls=1, **fields):
        self.model.reset_mock()
        values = replies if isinstance(replies,list) else [replies]
        self.model.side_effect = iter(json.dumps(reply) for reply in values if reply is not None)
        try:
            result = self.request('POST','/chat/message',{'project_id':'first',
                'database_id':(upload or self.work)['id'],'message':question,**fields})
        finally:
            self.model.side_effect = AssertionError('Unexpected inference')
        self.assertEqual(self.model.call_count,calls,result)
        return result

    def choose(self, pending, option):
        self.model.reset_mock()
        status, events = self.request('POST','/chat/clarification/stream',{'project_id':'first',
            'clarification_id':pending['id'],'option_id':option})
        self.assertEqual(status, 200, events)
        self.model.assert_not_called()
        return events[-1]

    def saved(self):
        return self.request('GET','/projects/first/analyses')[1]

    def test_metric_selection_on_two_databases_and_reopened_joined_chart(self):
        with closing(sqlite3.connect(self.work_path)) as db:
            expected, = db.execute('SELECT SUM(net) FROM cells').fetchone()
        status, result = self.send_metric('Show profit', self.draft(),
            dataset_id=self.work['id']+'::audit_notes')
        self.assertEqual(status,200,result)
        self.assertEqual(result['analysis_status'],'complete',result)
        self.assertEqual(result['results']['data'],[{'Profit':expected}])
        evidence = result['results']['documented_metric']
        self.assertEqual((evidence['metric_id'],evidence['context_revision'],evidence['unit']),
                         ('net_proceeds',self.revision,'USD'))
        prompt = self.model.call_args.kwargs['prompt']
        self.assertIn('Proceeds after costs',prompt)
        self.assertNotIn(self.dispatch['id'],prompt)
        self.assertNotIn('Default source',prompt)

        with closing(sqlite3.connect(self.dispatch_path)) as db:
            expected = db.execute('SELECT district,SUM(payout) FROM dispatch JOIN sections ON loc=code '
                                  'GROUP BY district ORDER BY district').fetchall()
        status, pending = self.send_metric('Show profit by district with a chart',
            self.draft('payout',self.dispatch_table,groups=['district'],chart='required',join=True),
            upload=self.dispatch)
        self.assertEqual(status, 200, pending)
        self.assertEqual(pending['analysis_status'],'clarification',pending)
        self.assertIn('Section responsible for the dispatch',self.model.call_args.kwargs['prompt'])
        completed = self.choose(pending,'run_report')['result']
        self.assertEqual(completed['analysis_status'],'complete',completed)
        result = completed['results']
        self.assertEqual(sorted(tuple(row.values()) for row in result['data']),expected)
        self.assertEqual(result['units'],{'Cleared margin':'EUR'})
        self.assertEqual(result['documented_metric']['metric_id'],'cleared_margin')
        self.assertEqual(result['documented_metric']['context_revision'],self.dispatch_revision)
        chart, = completed['analysis_package']['charts']
        self.assertEqual(chart['table_id'],'result')
        self.assertEqual((chart['specification']['x'],chart['specification']['y']),('district','Cleared margin'))
        reopened = next(row for row in self.saved() if row['id']==completed['id'])
        self.assertEqual(reopened['analysisPackage'],completed['analysis_package'])
        self.assertEqual(reopened['result'],result)

    def test_database_scoped_chat_ignores_browsed_table_and_pins_replaced_context(self):
        # The browser may have a different table selected for preview. Only the
        # explicit database_id and optional table_scope own this M2C request.
        draft = self.draft()
        status, first = self.send_metric('Show profit', draft, dataset_id=self.dispatch_table,
                                         authorized_analysis=draft['analysis_plan'])
        self.assertEqual(status, 200, first)
        self.assertEqual(first['analysis_status'], 'complete', first)
        self.assertEqual(first['results']['data'], [{'Profit': 30}])
        self.assertEqual(first['results']['documented_metric']['source_table'], self.work_table)
        self.assertEqual(first['results']['documented_metric']['context_revision'], self.revision)
        original = next(row for row in self.saved() if row['id'] == first['id'])
        self.assertEqual(original['datasetContext']['datasets'][self.work['id']], self.revision)

        replacement = self.replace('first', self.work, self.work_doc('EUR'))
        status, listed = self.request('GET', '/datasets/project/first/databases')
        self.assertEqual(status, 200)
        self.assertEqual({row['id']: row['context_version_id'] for row in listed}[self.work['id']], replacement)
        self.assertEqual({row['id']: row['context_version_id'] for row in listed}[self.dispatch['id']],
                         self.dispatch_revision)
        reopened = next(row for row in self.saved() if row['id'] == first['id'])
        self.assertEqual(reopened['datasetContext']['datasets'][self.work['id']], self.revision)
        self.assertEqual(reopened['result']['units'], {'Profit': 'USD'})

        fresh = self.send_metric('Show profit', draft, upload=self.work,
                                 authorized_analysis=draft['analysis_plan'])[1]
        self.assertEqual(fresh['results']['data'], [{'Profit': 30}])
        self.assertEqual(fresh['results']['units'], {'Profit': 'EUR'})
        self.assertEqual(fresh['results']['documented_metric']['context_revision'], replacement)

        pending = self.send_metric('Show proceeds', self.draft())[1]
        self.assertEqual(pending['analysis_status'], 'clarification', pending)
        self.replace('first', self.work, self.work_doc('JPY'))
        self.model.reset_mock()
        self.model.assert_not_called()
        status, events = self.request('POST', '/chat/clarification/stream', {
            'project_id': 'first', 'clarification_id': pending['id'], 'option_id': 'net_proceeds'})
        self.assertEqual(status, 200)
        self.assertEqual(events[-1]['status_code'], 409)
        self.assertIn('context changed', events[-1]['error'].lower())
        self.assertIn('fresh analysis', events[-1]['error'].lower())
        self.assertNotIn(pending['id'], {item['id'] for item in self.saved()})

    def test_wrong_measure_repair_and_scope_guard(self):
        year={'column':'year','operator':'==','value':2025,'value_type':'number'}
        wrong = self.draft('revenue',filters=[year])
        correct = self.draft(filters=[year])
        for changed in ('year','population','grouping','display','repeated'):
            with self.subTest(changed=changed), patch('app.services.planned_analysis.execute') as execute:
                attempt = deepcopy(correct)
                parameters = attempt['analysis_plan']['outputs'][0]['parameters']
                if changed=='year':
                    parameters['filters'][0]['value'] = 2024
                elif changed=='population':
                    parameters.pop('filters')
                elif changed=='grouping':
                    parameters['group_by'] = ['place']
                elif changed=='display':
                    attempt['analysis_plan']['chart_scope']['preference'] = 'required'
                else:
                    attempt = wrong
                status, report = self.send_metric('Show profit for 2025',[wrong,attempt],calls=2)
                self.assertEqual(status,200,report)
                self.assertEqual(report['analysis_status'],'incomplete',report)
                self.assertIn('SUM'.lower(),report['planner_diagnostics'][0]['error'])
                if changed == 'repeated':
                    self.assertIn('repeated the rejected normalized plan',report['content'])
                else:
                    self.assertIn('changed fields outside',report['content'])
                self.assertFalse(report['analysis_package']['tables'])
                execute.assert_not_called()
        self.assertEqual(self.saved(),[])
        _, pending = self.send_metric('Show profit for 2025',[wrong,correct],calls=2)
        self.assertEqual(pending['analysis_status'],'clarification',pending)
        result = self.choose(pending,'run_report')['result']
        self.assertEqual(result['results']['data'],[{'Profit':27}])
        self.assertEqual(result['results']['documented_metric']['scope']['filters'][0]['value'],2025)

    def test_technical_repair_and_semantic_rejection_share_the_call_budget(self):
        wrong = self.draft('revenue')
        malformed = deepcopy(wrong)
        malformed['analysis_plan']['outputs'][0]['parameters']['unknown'] = True
        _, report = self.send_metric('Show profit',[malformed,wrong],calls=2)
        self.assertEqual(report['analysis_status'],'incomplete',report)
        self.assertEqual(len(report['planner_diagnostics']),2)
        self.assertEqual(self.saved(),[])

        with patch.object(settings, 'LLM_PROVIDER', 'ollama'), patch.object(settings, 'OLLAMA_CHAT_REQUEST_TIMEOUT_SECONDS', 5):
            _, report = self.send_metric('Show profit', wrong)
        self.assertIn('Insufficient request time',report['content'])
        self.assertEqual(len(report['planner_diagnostics']),1)

    def test_required_population_and_grain_and_incomplete_reopening(self):
        doc = self.work_doc()
        metric = doc['metrics']['net_proceeds']
        predicate = {'column':'year','operator':'==','value':2025,'value_type':'number'}
        metric['required_filters'] = [predicate]
        metric['required_grouping'] = ['place']
        self.replace('first',self.work,doc)
        for missing in (self.draft(groups=['place']), self.draft(filters=[predicate])):
            _, report = self.send_metric('Show profit',[missing,missing],calls=2)
            self.assertEqual(report['analysis_status'],'incomplete',report)
            self.assertIn('documented',report['planner_diagnostics'][0]['error'])
        _, pending = self.send_metric('Show profit',self.draft(filters=[predicate],groups=['place']))
        grouped = self.choose(pending,'run_report')['result']
        self.assertEqual(sorted(tuple(row.values()) for row in grouped['results']['data']),
                         [('Aster',11),('Birch',16)])
        self.assertEqual(grouped['results']['documented_metric']['required_grouping'], ['place'])

        fixture = self.root/'survey.sqlite'
        with closing(sqlite3.connect(fixture)) as db, db:
            db.executescript("""
                CREATE TABLE readings(period INTEGER, magnitude);
                INSERT INTO readings VALUES (1,17),(1,31),(2,'40');
            """)
        upload = self.upload('first',fixture)
        table, = upload['tables']
        original = self.replace('first',upload,{'version':1,'tables':{
            'readings':{'columns':{'magnitude':{'unit':self.claim('m')}}}},
            'metrics':{'distance':self.metric('readings','magnitude','Measured distance',[])}})
        first = self.draft('magnitude',table,filters=[{'column':'period','operator':'==','value':1}])
        second = self.draft('magnitude',table,filters=[{'column':'period','operator':'==','value':2}])
        second['analysis_plan']['outputs'][0]['id'] = 'failed'
        first['analysis_plan']['outputs'].extend(second['analysis_plan']['outputs'])
        # Use typed authorization to exercise the ordinary incomplete-report
        # path. Failed button actions retain the pending choice by design.
        report = self.send_metric('Show distance',first,upload=upload,authorized_analysis=first['analysis_plan'])[1]
        self.assertEqual(report['analysis_status'],'incomplete',report)
        self.assertEqual(report['results']['data'],[{'Profit':48}])
        self.assertEqual([item['id'] for item in report['analysis_package']['tables']],['result'])
        self.assertFalse(report['analysis_package']['charts'])
        saved = next(item for item in self.saved() if item['id']==report['id'])
        self.assertEqual(saved['datasetContext']['datasets'][upload['id']],original)
        self.assertEqual(saved['result']['documented_metric']['context_revision'],original)

    def test_clarifications_stale_pending_and_explicit_column(self):
        _, pending = self.send_metric('Show proceeds',self.draft())
        self.assertEqual(pending['analysis_status'],'clarification',pending)
        _, reopened = self.request('GET','/projects/first/pending-clarification')
        self.assertEqual(reopened['clarification'],pending['clarification'])
        self.assertEqual({choice['id'] for choice in reopened['clarification']['options']},
                         {'net_proceeds','gross_proceeds'})
        chosen = self.choose(pending,'gross_proceeds')
        self.assertIn('result',chosen,chosen)
        result = chosen['result']
        self.assertEqual(result['results']['data'],[{'Gross proceeds':120}])
        self.assertEqual(result['results']['documented_metric']['binding'],'confirmed_choice')
        _, stale = self.send_metric('Show proceeds',self.draft())
        self.replace('first',self.work,self.work_doc('JPY'))
        self.assertEqual(self.choose(stale,'net_proceeds')['status_code'],409)

        _, free = self.send_metric('Show return for all cells',
            {'intent':'SIMPLE','context_action':'clarify','clarification':'Which metric defines return?'})
        self.assertEqual(free['clarification']['options'],[])
        _, confirmation = self.send_metric('net_proceeds',self.draft(),clarification_id=free['id'])
        self.assertEqual(confirmation['analysis_status'],'clarification',confirmation)
        report = self.choose(confirmation,'run_report')['result']
        self.assertEqual(report['question'],'Show return for all cells')
        self.assertEqual(report['results']['units'],{'Profit':'JPY'})
        self.assertEqual(report['results']['documented_metric']['binding'],'typed_reply')

        _, guessed = self.send_metric('Show efficiency',self.draft('revenue'))
        self.assertEqual(guessed['analysis_status'],'clarification',guessed)
        self.assertFalse(guessed.get('results'))

        raw = self.upload('first',self.work_path)
        _, result = self.send_metric('sum revenue',self.draft('revenue',raw['id']+'::cells'),upload=raw)
        self.assertEqual(result['analysis_status'],'complete',result)
        self.assertEqual(result['results']['data'],[{'Sum of revenue':120}])
        self.assertEqual(result['results']['documented_metric']['authority'],'explicit_user_column')
        self.assertIsNone(result['results']['documented_metric']['unit'])

    def test_database_free_text_clarification_resumes_original_scope_and_rejects_stale_context(self):
        clarification = {'intent':'SIMPLE','context_action':'clarify',
                         'clarification':'Which documented metric should I use?'}
        _, pending = self.send_metric('Show unusual surplus.', clarification)
        self.assertEqual(pending['analysis_status'], 'clarification', pending)
        self.assertEqual(pending['clarification']['options'], [])
        self.assertEqual(pending['clarification']['project_id'], 'first')
        self.assertEqual(pending['clarification']['database_id'], self.work['id'])
        self.assertIsNone(pending['clarification'].get('table_scope'))

        _, restored = self.request('GET', '/projects/first/pending-clarification')
        self.assertEqual(restored['clarification']['id'], pending['clarification']['id'])
        self.assertEqual(restored['clarification']['project_id'], 'first')
        self.assertEqual(restored['clarification']['database_id'], self.work['id'])

        _, confirmation = self.send_metric('net_proceeds', self.draft('net'),
                                           clarification_id=pending['clarification']['id'])
        self.assertEqual(confirmation['analysis_status'], 'clarification', confirmation)
        self.assertIn('run_report', {option['id'] for option in confirmation['clarification']['options']})
        self.assertEqual(confirmation['clarification']['database_id'], self.work['id'])
        completed = self.choose(confirmation, 'run_report')['result']
        self.assertEqual(completed['analysis_status'], 'complete', completed)
        self.assertEqual(completed['results']['data'], [{'Profit': 30}])
        self.assertEqual(completed['results']['units'], {'Profit': 'USD'})
        saved = next(item for item in self.saved() if item['id'] == completed['id'])
        self.assertEqual(saved['result']['data'], [{'Profit': 30}])
        self.assertEqual(saved['datasetContext']['datasets'][self.work['id']], self.revision)

        _, stale = self.send_metric('Show unusual surplus.', clarification)
        saved_ids = {item['id'] for item in self.saved()}
        self.replace('first', self.work, self.work_doc('EUR'))
        self.model.reset_mock()
        status, error = self.request('POST', '/chat/message', {
            'project_id': 'first', 'database_id': self.work['id'],
            'clarification_id': stale['clarification']['id'], 'message': 'net_proceeds'})
        self.assertEqual(status, 409, error)
        self.assertIn('context changed', str(error).lower())
        self.model.assert_not_called()
        self.assertEqual({item['id'] for item in self.saved()}, saved_ids)

        self.model.reset_mock()
        status, error = self.request('POST', '/chat/message', {
            'project_id': 'second', 'database_id': self.work['id'],
            'clarification_id': stale['clarification']['id'], 'message': 'net_proceeds'})
        self.assertIn(status, (400, 404, 409), error)
        self.model.assert_not_called()

    def test_unsupported_and_isolation_stop_without_calculation(self):
        _, report = self.send_metric('Show margin rate',None,calls=0)
        self.assertEqual(report['analysis_status'],'unsupported',report)
        self.assertIn('weighted ratio',report['content'])
        wrong = self.draft('payout',self.dispatch_table)
        status, report = self.send_metric('Show profit',[wrong,wrong],calls=2)
        self.assertEqual(status,200,report)
        self.assertEqual(report['analysis_status'],'incomplete')
        self.assertIn('selected database and explicit table scope', report['planner_diagnostics'][0]['error'])
        status, report = self.send_metric('Show profit',[self.draft(),self.draft()],calls=2,
                                         table_scope=self.work['id']+'::audit_notes')
        self.assertEqual(status,200,report)
        self.assertIn('explicit table scope',report['planner_diagnostics'][0]['error'])
        status, _ = self.send_metric('Show profit',None,project_id='second',calls=0)
        self.assertEqual(status,404)
        self.assertEqual(self.saved(),[])
