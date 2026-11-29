import copy
import json
import sqlite3
from unittest.mock import patch

import pandas as pd
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.analysis.operations import ContractError, execute, guard_repair, matches, validate_plan
from app.api.v1.chat import process_chat_message
from app.api.v1.projects import list_saved_analyses
from app.models.chat import ChatRequest
from app.models.project import DBProject
from app.services.analysis_context import load_context
from app.storage.sqlite.session import Base
from test_catalog_neutrality import Offline


COLLECTIONS = [
    ('2024-01-10', 'North', 50, 'posted'), ('2024-01-11', 'North', 50, 'posted'),
    ('2024-01-12', 'North', None, 'posted'), ('2024-02-03', 'West', None, 'posted'),
    ('2024-03-14', None, 12, 'posted'), ('2024-03-17', 'West', 0, 'posted'),
    ('2024-04-01', 'Rejected', 200, 'void'), ('2025-06-02', 'North', 75, 'posted'),
    ('2025-06-03', 'East', 10, 'posted'),
]
ENERGY = [
    ('2025-01-01', 'Array A', 'usable'), ('2025-03-31', 'Array A', 'usable'),
    ('2025-04-01', 'Array B', 'usable'), ('2025-10-12', None, 'usable'),
    ('2025-10-14', 'Disabled', 'ignored'), ('2024-02-01', 'Old', 'usable'),
]


class GroupedCalendarTest(Offline):
    def setUp(self):
        super().setUp()
        self.engine = create_engine('sqlite:///' + str(self.root / 'history.db'))
        self.addCleanup(self.engine.dispose)
        Base.metadata.create_all(self.engine)
        with Session(self.engine) as db:
            db.add(DBProject(id='test', name='Calendar'))
            db.commit()
        self.db_path = self.root / 'receipts.sqlite'
        self.receipts = 'receipts.sqlite::collections'
        self.energy = 'meter_events.csv'
        with sqlite3.connect(self.db_path) as db:
            db.execute('CREATE TABLE collections (posted_on TEXT, region TEXT, amount REAL, status TEXT)')
            db.executemany('INSERT INTO collections VALUES (?,?,?,?)', COLLECTIONS)
            db.execute('CREATE TABLE other (ref INTEGER)')
        self.profiles[self.receipts] = self.catalog['tables'][self.receipts] = {
            'columns': ['posted_on', 'region', 'amount', 'status'],
        }
        self.dataset(self.energy, pd.DataFrame(ENERGY, columns=['recorded_on', 'station', 'quality']))

    def draft(self, source, year):
        if source == self.receipts:
            parameters = dict(date_column='posted_on', category_column='region', grain='month',
                              metric=dict(name='Cleared', aggregation='sum', expression={'column': 'amount'}, unit='USD'),
                              filters=[dict(column='status', operator='==', value='posted')])
        else:
            parameters = dict(date_column='recorded_on', category_column='station', grain='quarter',
                              metric=dict(name='Readings', aggregation='count'),
                              filters=[dict(column='quality', operator='==', value='usable')])
        return {'intent': 'SIMPLE', 'context_action': 'standalone', 'analysis_plan': {
            'source': {'tables': [source]}, 'chart_scope': {'preference': 'required'},
            'outputs': [{'id': 'trend', 'kind': 'calendar_aggregate', 'parameters': {**parameters, 'years': [year]}}],
        }}

    def send(self, draft):
        source, = draft['analysis_plan']['source']['tables']
        with Session(self.engine) as db, patch('app.llm.client.OllamaClient.call_model',
                                                return_value=json.dumps(draft)) as model:
            response, _ = process_chat_message(ChatRequest(project_id='test', dataset_id=source,
                                                          message='Generate the selected time report.',
                                                          authorized_analysis=draft['analysis_plan']), db, lambda _: None)
        model.assert_called_once()
        return response

    def assert_report(self, response, expected, unit=None):
        self.assertEqual(response['analysis_status'], 'complete', response['content'])
        pack = response['analysis_package']
        table, = pack['tables']
        result = table['result']
        self.assertEqual([tuple(row[c] for c in result['columns']) for row in result['data']], expected)
        self.assertEqual(result['units'], {result['columns'][-1]: unit} if unit else {})
        self.assertEqual(pack['charts'][0]['table_id'], table['id'])
        self.assertTrue(matches('calendar_aggregate', table['parameters'], result))
        altered = copy.deepcopy(result)
        altered['calendar_chart']['category'] = result['columns'][0]
        self.assertFalse(matches('calendar_aggregate', table['parameters'], altered))
        with Session(self.engine) as db:
            reopened = next(s for s in list_saved_analyses('test', db) if s['id'] == response['id'])
        self.assertEqual(reopened['analysisPackage'], pack)
        return result

    def monthly_oracle(self, year):
        with sqlite3.connect(self.db_path) as db:
            return db.execute("""
                WITH RECURSIVE months(m) AS (SELECT 1 UNION ALL SELECT m+1 FROM months WHERE m<12),
                eligible AS (SELECT * FROM collections WHERE substr(posted_on,1,4)=? AND status='posted'),
                groups AS (SELECT DISTINCT region FROM eligible)
                SELECT printf('%s-%02d',?,m), groups.region, SUM(eligible.amount)
                FROM months CROSS JOIN groups LEFT JOIN eligible ON eligible.region IS groups.region
                 AND CAST(strftime('%m',eligible.posted_on) AS INTEGER)=m
                GROUP BY m,groups.region ORDER BY m,groups.region IS NULL,groups.region
            """, (str(year), str(year))).fetchall()

    def test_monthly_sum_keeps_missing_categories_null_amounts_and_true_zero(self):
        first = self.send(self.draft(self.receipts, 2024))
        result = self.assert_report(first, self.monthly_oracle(2024), 'USD')
        self.assertEqual(result['verification']['annual_totals'], {'2024': 112.0})
        self.assertEqual(result['verification']['missing_category_count'], 1)
        self.assertEqual(result['verification']['missing_measure_count'], 2)
        self.assertEqual(result['source_observation_count'], 6)
        self.assertIn({'Month': '2024-03', 'region': 'West', 'Cleared': 0}, result['data'])
        self.assertIn({'Month': '2024-02', 'region': 'West', 'Cleared': None}, result['data'])

        with Session(self.engine) as db:
            prior, = load_context(db, 'test')['recent_successes']
        next_draft = self.draft(self.receipts, 2025)
        next_draft.update(context_action='inherit', reference_message_id=prior['message_id'],
                          changed_fields=['outputs.trend.parameters.years'])
        next_draft['analysis_plan']['outputs'][0]['reference_output_id'] = 'trend'
        followup = self.send(next_draft)
        self.assert_report(followup, self.monthly_oracle(2025), 'USD')
        first_plan = first['analysis_plan']
        changed = copy.deepcopy(first_plan)
        changed['outputs'][0]['parameters']['years'] = [2025]
        self.assertEqual(followup['analysis_plan'], changed)

    def test_quarterly_counts_on_flat_file_match_sql_and_keep_all_quarters(self):
        with sqlite3.connect(':memory:') as db:
            pd.read_csv(self.root / self.energy).to_sql('observations', db, index=False)
            expected = db.execute("""
                WITH quarters(q) AS (VALUES (1),(2),(3),(4)),
                eligible AS (
                  SELECT *, (CAST(strftime('%m',recorded_on) AS INTEGER)-1)/3+1 AS quarter
                  FROM observations WHERE strftime('%Y',recorded_on)='2025' AND quality='usable'
                ), groups AS (SELECT DISTINCT station FROM eligible)
                SELECT printf('2025-Q%d',q), groups.station, COUNT(eligible.recorded_on)
                FROM quarters CROSS JOIN groups LEFT JOIN eligible ON eligible.station IS groups.station AND eligible.quarter=q
                GROUP BY q,groups.station ORDER BY q,groups.station IS NULL,groups.station
            """).fetchall()
        result = self.assert_report(self.send(self.draft(self.energy, 2025)), expected)
        self.assertEqual(result['verification']['annual_totals'], {'2025': 4})
        self.assertEqual(result['verification']['category_count'], 3)
        self.assertEqual(result['verification']['missing_category_count'], 1)

    def test_no_groups_and_all_null_sums_do_not_invent_values(self):
        draft = self.draft(self.receipts, 2026)
        draft['analysis_plan']['chart_scope']['preference'] = 'automatic'
        response = self.send(draft)
        self.assertEqual(response['analysis_status'], 'complete')
        self.assertEqual(response['results']['data'], [])
        self.assertEqual(response['analysis_package']['charts'], [])
        self.assertEqual(response['results']['verification']['annual_totals'], {'2026': None})
        self.assertIn('No source rows matched', response['content'])
        draft['analysis_plan']['outputs'][0]['parameters']['years'] = [2024]
        draft['analysis_plan']['outputs'][0]['parameters']['filters'].append(
            dict(column='posted_on', operator='==', value='2024-02-03'))
        result = self.send(draft)
        self.assertEqual(result['analysis_status'], 'complete')
        self.assertEqual(result['analysis_package']['charts'], [])
        self.assertTrue(all(row['Cleared'] is None for row in result['results']['data']))
        self.assertEqual(result['results']['verification']['annual_totals'], {'2024': None})

    def test_plan_rejects_multiple_sources_year_overlays_and_semantic_repairs(self):
        draft = self.draft(self.receipts, 2024)
        joined = copy.deepcopy(draft)
        joined['analysis_plan']['source']['tables'].append('receipts.sqlite::other')
        with self.assertRaisesRegex(ContractError, 'one source table'):
            validate_plan(joined)
        compare = copy.deepcopy(draft)
        compare['analysis_plan']['outputs'][0]['parameters'].update(compare=True, years=[2024, 2025])
        with self.assertRaisesRegex(ContractError, 'chronological years'):
            validate_plan(compare)
        replacement = copy.deepcopy(draft)
        replacement['analysis_plan']['outputs'][0]['parameters']['category_column'] = 'status'
        with self.assertRaisesRegex(ContractError, 'category_column'):
            guard_repair(draft, replacement)

    def test_row_budget_fails_explicitly_without_truncating_categories(self):
        draft = self.draft(self.receipts, 2024)
        with patch('app.analysis.calendar.MAX_GROUPED_ROWS', 24):
            result = self.send(draft)
        self.assertEqual(result['analysis_status'], 'failed')
        self.assertIn('period/category rows', result['content'])
        self.assertEqual(result['analysis_package']['tables'], [])

    def test_ungrouped_calendar_retains_its_zero_and_comparison_contract(self):
        source = pd.DataFrame({'day': ['2024-01-01', '2025-04-01'], 'amount': [7, 8]})
        params = dict(date_column='day', years=[2024, 2025], grain='quarter', compare=True,
                      metric={'name': 'Energy', 'aggregation': 'sum', 'expression': {'column': 'amount'}})
        result = execute('calendar_aggregate', params, source)
        self.assertEqual(result['data'][0], {'Quarter': 'Q1', 'Energy 2024': 7.0, 'Energy 2025': 0.0})
        self.assertEqual(result['data'][1], {'Quarter': 'Q2', 'Energy 2024': 0.0, 'Energy 2025': 8.0})
        self.assertEqual(result['calendar_chart']['series'], ['Energy 2024', 'Energy 2025'])
        params.update(compare=False, category_column='status')
        source['status'] = ['A', 'B']
        self.assertEqual(execute('calendar_aggregate', params, source)['data'][-2:], [
            {'Quarter': '2025-Q4', 'status': 'A', 'Energy': None},
            {'Quarter': '2025-Q4', 'status': 'B', 'Energy': None},
        ])
