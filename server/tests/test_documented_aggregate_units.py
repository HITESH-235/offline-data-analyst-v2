import json
import sqlite3
from unittest.mock import patch

import pandas as pd
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.analysis.operations import matches
from app.api.v1.chat import process_chat_message
from app.api.v1.projects import list_saved_analyses
from app.models.chat import ChatRequest
from app.models.project import DBProject
from app.storage.sqlite.session import Base
from test_catalog_neutrality import Offline
from test_joined_aggregation import BILLING, key


class DocumentedAggregateUnitsTest(Offline):
    def setUp(self):
        super().setUp()
        self.engine = create_engine('sqlite:///' + str(self.root / 'history.db'))
        self.addCleanup(self.engine.dispose)
        Base.metadata.create_all(self.engine)
        self.db = self.enterContext(Session(self.engine))
        self.db.add(DBProject(id='units', name='Units'))
        self.db.commit()
        self.filename = 'measurements.csv'
        self.dataset(self.filename, pd.DataFrame({
            'station': ['A', 'A', 'B'], 'pressure': [2, 6, 10], 'unmapped_cents': [5, None, 9],
        }), {'units': {'pressure': 'kPa'}})

    def send(self, source, group, measure, message):
        plan = {'intent': 'SIMPLE', 'analysis_plan': {
            'source': source, 'chart_scope': {'preference': 'required'},
            'outputs': [{'id': 'report', 'kind': 'aggregation',
                         'parameters': {'group_by': [group], 'measures': [measure]}}],
        }}
        with patch('app.llm.client.OllamaClient.call_model', return_value=json.dumps(plan)) as model:
            result, _ = process_chat_message(ChatRequest(project_id='units', dataset_id=source['tables'][0],
                                                         message=message,authorized_analysis=plan['analysis_plan']), self.db, lambda _: None)
        model.assert_called_once()
        return result

    def assert_report(self, result, label, units, expected):
        self.assertEqual(result['analysis_status'], 'complete', result['content'])
        package = result['analysis_package']
        output, = package['tables']
        data = output['result']
        self.assertEqual(data['units'], units)
        self.assertEqual([row[label] for row in data['data']], expected)
        self.assertTrue(matches('aggregation', output['parameters'], data))
        self.assertEqual(package['requirements']['outputs'][0]['parameters'], output['parameters'])
        self.assertEqual(package['charts'][0]['table_id'], output['id'])
        with Session(self.engine) as db:
            reopened = next(item for item in list_saved_analyses('units', db) if item['id'] == result['id'])
        self.assertEqual(reopened['analysisPackage'], package)
        return output

    def flat(self, operation='mean', column='pressure', label='Measure', **kwargs):
        measure = dict(id='measure', column=column, operation=operation, label=label, **kwargs)
        return self.send({'tables': [self.filename]}, 'station', measure, 'Summarize readings by station.')

    def test_joined_title_only_currency_is_bound_to_the_exact_qualified_input(self):
        with sqlite3.connect(self.root / 'billing.sqlite') as db:
            db.executescript(BILLING)
            db.execute('ALTER TABLE invoices ADD COLUMN payment_amount INTEGER DEFAULT 999')
            expected = [value for (value,) in db.execute(
                'SELECT SUM(p.payment_amount) FROM payments p JOIN invoices i ON paid_invoice=invoice_id '
                'GROUP BY region ORDER BY region')]
        invoices, payments = 'billing.sqlite::invoices', 'billing.sqlite::payments'
        for table, columns, unit in [(invoices, ['invoice_id', 'region', 'payment_amount'], 'EUR'),
                                     (payments, ['payment_id', 'paid_invoice', 'payment_amount'], 'USD')]:
            self.profiles[table] = self.catalog['tables'][table] = {
                'columns': columns, 'documented_semantics': {'units': {'payment_amount': unit}},
            }
        source = {'tables': [invoices, payments],
                  'join_keys': [key('billing.sqlite', 'payments', 'paid_invoice', 'invoices', 'invoice_id')]}
        label = 'Total Collections (USD)'
        result = self.send(source, 'region', dict(id='collections', column='payments.payment_amount',
                                                  operation='sum', label=label), 'Total collections in USD by region.')
        output = self.assert_report(result, label, {label: 'USD'}, expected)
        self.assertEqual(output['parameters']['measures'][0]['column'], payments + '.payment_amount')

    def test_flat_unit_preserving_aggregations(self):
        for operation, expected in [('mean', [4, 10]), ('sum', [8, 10]), ('min', [2, 10]), ('max', [6, 10])]:
            with self.subTest(operation=operation):
                result = self.flat(operation)
                self.assert_report(result, 'Measure', {'Measure': 'kPa'}, expected)
                self.assertNotIn('unit', result['analysis_plan']['outputs'][0]['parameters']['measures'][0])

    def test_counts_and_unknown_units_do_not_borrow_measurement_units(self):
        for operation in ['count', 'count_distinct']:
            self.assert_report(self.flat(operation), 'Measure', {}, [2, 1])
        label = 'Unknown (USD)'
        self.assert_report(self.flat('sum', 'unmapped_cents', label), label, {}, [5, 9])

    def test_conflict_stops_calculation(self):
        result = self.flat(unit='bar')
        self.assertEqual(result['analysis_status'], 'failed', result['content'])
        self.assertIn('documented unit', result['content'])
        self.assertIn('kPa', result['content'])
        self.assertIn('bar', result['content'])
        self.assertEqual(result['analysis_package']['tables'], [])

    def test_explicit_conversion_keeps_target_and_unlabelled_conversion_stays_unspecified(self):
        self.assert_report(self.flat(unit='Pa', divide_by=0.001), 'Measure', {'Measure': 'Pa'}, [4000, 10000])
        self.assert_report(self.flat(divide_by=1000), 'Measure', {}, [0.004, 0.01])
