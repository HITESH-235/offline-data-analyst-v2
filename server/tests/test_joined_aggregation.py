import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.api.v1.chat import process_chat_message
from app.api.v1.projects import list_saved_analyses
from app.core.config import settings
from app.models.chat import ChatRequest
from app.models.project import DBProject
from app.services.metadata_service import MetadataService
from app.storage.sqlite.session import Base


BILLING = '''
CREATE TABLE invoices (invoice_id TEXT PRIMARY KEY, region TEXT, invoice_amount INTEGER);
CREATE TABLE payments (payment_id TEXT PRIMARY KEY, paid_invoice TEXT REFERENCES invoices(invoice_id), payment_amount INTEGER);
CREATE TABLE line_items (line_id TEXT PRIMARY KEY, billed_invoice TEXT REFERENCES invoices(invoice_id), line_amount INTEGER);
INSERT INTO invoices VALUES ('A','North',120),('B','South',80),('C','North',70);
INSERT INTO payments VALUES ('P1','A',50),('P2','A',50),('P3','B',30);
INSERT INTO line_items VALUES ('L1','A',20),('L2','A',30),('L3','A',55),('L4','B',40),('L5','B',25),('L6','C',70);
'''

SUBSCRIPTIONS = '''
CREATE TABLE territories (code TEXT PRIMARY KEY, label TEXT) WITHOUT ROWID;
CREATE TABLE memberships (member TEXT PRIMARY KEY, territory TEXT REFERENCES territories(code), label TEXT);
CREATE TABLE collections (member TEXT REFERENCES memberships(member), sequence INTEGER, value INTEGER,
                          PRIMARY KEY (member, sequence)) WITHOUT ROWID;
INSERT INTO territories VALUES ('E','East'),('W','West');
INSERT INTO memberships VALUES ('M1','E','Individual'),('M2','W','Company');
INSERT INTO collections VALUES ('M1',1,40),('M1',2,40),('M2',1,30);
'''


def key(database, child, child_column, parent, parent_column):
    return {'from_table': f'{database}::{child}', 'from_column': child_column,
            'to_table': f'{database}::{parent}', 'to_column': parent_column}


class JoinedAggregationTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.catalog = {'tables': {}}
        for database, script in [('billing.sqlite', BILLING), ('subscriptions.sqlite', SUBSCRIPTIONS)]:
            with sqlite3.connect(self.root / database) as conn:
                conn.executescript(script)
                for table, in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'"):
                    columns = [row[1] for row in conn.execute('SELECT * FROM pragma_table_info(?)', (table,))]
                    self.catalog['tables'][f'{database}::{table}'] = {'columns': columns}
        self.enterContext(patch.object(settings, 'DATASETS_DIR', str(self.root)))
        self.enterContext(patch.object(settings, 'WORKSPACE_DIR', str(self.root)))
        self.enterContext(patch.object(MetadataService, 'get_catalog_index', return_value=self.catalog))
        self.enterContext(patch.object(MetadataService, 'get_profile', side_effect=self.catalog['tables'].get))
        engine = create_engine('sqlite://')
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        self.db = self.enterContext(Session(engine))
        self.db.add(DBProject(id='join-audit', name='Join audit'))
        self.db.commit()

    def send(self, database, tables, keys, column, group=None, filters=None, other_outputs=(), population=None):
        source = {'tables': [f'{database}::{table}' for table in tables], 'join_keys': keys}
        if population:
            source['population'] = population
        parameters = {'measures': [{'id': 'amount', 'column': column, 'operation': 'sum', 'label': 'Total'}]}
        if group:
            parameters['group_by'] = [group]
        if filters:
            parameters['filters'] = filters
        plan = {'intent': 'SIMPLE', 'context_action': 'standalone', 'analysis_plan': {
            'source': source, 'outputs': [{'id': 'report', 'kind': 'aggregation', 'parameters': parameters}, *other_outputs],
            'chart_scope': {'preference': 'required' if group else 'automatic'}}}
        with patch('app.llm.client.OllamaClient.call_model', return_value=json.dumps(plan)) as model:
            result, failed = process_chat_message(
                ChatRequest(project_id='join-audit', dataset_id=source['tables'][0], message='Calculate the requested totals.',
                            authorized_analysis=plan['analysis_plan']),
                self.db, lambda _: None)
        model.assert_called_once()
        return result, failed

    def test_qualified_report_matches_independent_sql_across_two_schemas_and_reopens(self):
        cases = [
            ('billing.sqlite', ['invoices', 'payments'], [key('billing.sqlite', 'payments', 'paid_invoice', 'invoices', 'invoice_id')],
             'billing.sqlite::payments.payment_amount', 'billing.sqlite::invoices.region', 'region',
             'SELECT region,SUM(payment_amount) FROM payments JOIN invoices ON paid_invoice=invoice_id GROUP BY region'),
            ('subscriptions.sqlite', ['territories', 'memberships', 'collections'],
             [key('subscriptions.sqlite', 'collections', 'member', 'memberships', 'member'),
              key('subscriptions.sqlite', 'memberships', 'territory', 'territories', 'code')],
             'collections.value', 'subscriptions.sqlite::territories.label', 'subscriptions.sqlite::territories.label',
             'SELECT t.label,SUM(c.value) FROM collections c JOIN memberships m USING (member) '
             'JOIN territories t ON m.territory=t.code GROUP BY t.label'),
        ]
        for database, tables, keys, column, group, label, oracle in cases:
            with self.subTest(database=database):
                result, failed = self.send(database, tables, keys, column, group)
                self.assertFalse(failed, result)
                package = result['analysis_package']
                with sqlite3.connect(self.root / database) as conn:
                    expected = conn.execute(oracle).fetchall()
                self.assertEqual([(row[label], row['Total']) for row in package['tables'][0]['result']['data']], expected)
                self.assertEqual(package['tables'][0]['source']['join_keys'], keys)
                self.assertEqual(package['charts'][0]['table_id'], package['tables'][0]['id'])
                reopened = next(item for item in list_saved_analyses('join-audit', self.db) if item['id'] == result['id'])
                self.assertEqual(reopened['analysisPackage'], package)

    def test_fanout_blocks_child_and_parent_totals_without_publishing_them(self):
        payment_key = key('billing.sqlite', 'payments', 'paid_invoice', 'invoices', 'invoice_id')
        line_key = key('billing.sqlite', 'line_items', 'billed_invoice', 'invoices', 'invoice_id')
        for tables, keys, column in [
            (['invoices', 'line_items', 'payments'], [line_key, payment_key], 'payments.payment_amount'),
            (['invoices', 'line_items'], [line_key], 'invoices.invoice_amount'),
        ]:
            with self.subTest(column=column):
                result, failed = self.send('billing.sqlite', tables, keys, column)
                self.assertTrue(failed, result)
                self.assertIn('Join repeats contributing rows', result['content'])
                self.assertEqual(result.get('analysis_package', {}).get('tables', []), [])

    def test_filters_apply_before_grain_check_and_separate_totals_keep_their_ids(self):
        keys = [key('billing.sqlite', 'payments', 'paid_invoice', 'invoices', 'invoice_id')]
        result, failed = self.send('billing.sqlite', ['invoices', 'payments'], keys, 'invoices.invoice_amount',
                                   filters=[{'column': 'payments.payment_id', 'operator': '==', 'value': 'P1'}],
                                   population={'grain_table':'billing.sqlite::invoices','mode':'matched_only'})
        self.assertFalse(failed, result)
        self.assertEqual(result['results']['data'], [{'Total': 120}])
        line_total = {'id': 'lines', 'kind': 'aggregation', 'source': {'tables': ['billing.sqlite::line_items']},
                      'parameters': {'measures': [{'id': 'billed', 'column': 'line_amount', 'operation': 'sum', 'label': 'Billed'}]}}
        result, failed = self.send('billing.sqlite', ['payments'], [], 'payment_amount', other_outputs=[line_total])
        self.assertFalse(failed, result)
        with sqlite3.connect((self.root / 'billing.sqlite').as_uri() + '?mode=ro', uri=True) as conn:
            expected_lines = conn.execute('SELECT SUM(line_amount) FROM line_items').fetchone()[0]
        self.assertEqual(expected_lines, 240)
        self.assertEqual([(table['id'], table['result']['data']) for table in result['analysis_package']['tables']],
                         [('report', [{'Total': 130}]), ('lines', [{'Billed': expected_lines}])])

    def test_joined_nonaggregate_requires_a_proven_contributing_grain(self):
        from app.services.dataset_manager import DatasetManager
        database='billing.sqlite'
        keys=[key(database,'payments','paid_invoice','invoices','invoice_id')]
        tables=[f'{database}::payments',f'{database}::invoices']
        from app.analysis.operations import execute
        from app.analysis.joined_aggregation import JoinedGrainError

        snapshot=DatasetManager.load_joined_snapshot(tables,keys)
        amount=lambda column: {'measures':[{'id':'amount','column':column,'operation':'sum','label':'Total'}]}
        self.assertEqual(execute('aggregation',amount('payment_amount'),snapshot)['data'],[{'Total':130}])
        with self.assertRaisesRegex(JoinedGrainError,'Join repeats contributing rows'):
            execute('aggregation',amount('invoice_amount'),snapshot)
        with sqlite3.connect(self.root/database) as db:
            db.execute("DELETE FROM payments WHERE payment_id='P2'")
            db.execute("INSERT INTO payments VALUES ('P4','C',15)")
        one_to_one=DatasetManager.load_joined_snapshot(tables,keys)
        self.assertEqual(execute('aggregation',amount('invoice_amount'),one_to_one)['data'],[{'Total':270}])

    @patch('app.core.constants.CUSTOM_PYTHON_ENABLED', True)
    def test_custom_joined_python_stops_before_selector_and_sandbox(self):
        from app.llm.agent import Agent
        from app.services.planned_analysis import UnsupportedOperation

        sources=['billing.sqlite::payments','billing.sqlite::invoices']
        contract={'outputs':[{'id':'matrix','kind':'correlation','source_tables':sources,
                             'parameters':{'columns':['invoice_amount','payment_amount']}}]}
        with patch('app.llm.table_selector.TableSelector.select_tables') as selector, patch('app.llm.agent._execute_tool') as tool:
            with self.assertRaisesRegex(UnsupportedOperation,'cannot establish contributing row grain'):
                Agent.run('Compare measurements.', 'COMPLEX',{},sources[0],completion_contract=contract)
        selector.assert_not_called()
        tool.assert_not_called()

    def test_ambiguous_bare_column_is_rejected(self):
        keys = [key('subscriptions.sqlite', 'memberships', 'territory', 'territories', 'code')]
        result, failed = self.send('subscriptions.sqlite', ['memberships', 'territories'], keys, 'member', 'label')
        self.assertTrue(failed, result)
        self.assertIn("ambiguous joined column 'label'", result['content'])

    def test_declared_shared_key_preserves_output_name_and_checks_both_grains(self):
        keys = [key('subscriptions.sqlite', 'collections', 'member', 'memberships', 'member')]
        for tables in (['collections', 'memberships'], ['memberships', 'collections']):
            with self.subTest(tables=tables):
                result, failed = self.send('subscriptions.sqlite', tables, keys, 'value', 'member')
                self.assertFalse(failed, result)
                self.assertEqual(result['results']['data'],
                                 [{'member': 'M1', 'Total': 80}, {'member': 'M2', 'Total': 30}])
        # Counting a repeated membership key as a measure would pass if the
        # alias silently picked the collection table's row identity.
        plan = {'intent': 'SIMPLE', 'analysis_plan': {
            'source': {'tables': ['subscriptions.sqlite::collections', 'subscriptions.sqlite::memberships'],
                       'join_keys': keys},
            'outputs': [{'id': 'report', 'kind': 'aggregation', 'parameters': {
                'measures': [{'id': 'n', 'column': 'member', 'operation': 'count', 'label': 'Count'}]}}],
        }}
        with patch('app.llm.client.OllamaClient.call_model', return_value=json.dumps(plan)):
            result, failed = process_chat_message(
                ChatRequest(project_id='join-audit', dataset_id='subscriptions.sqlite::collections',
                            message='Count member.',authorized_analysis=plan['analysis_plan']), self.db, lambda _: None)
        self.assertTrue(failed, result)
        self.assertIn('Join repeats contributing rows', result['content'])
        self.assertEqual(result.get('analysis_package', {}).get('tables', []), [])

    def test_collation_equality_cannot_make_different_key_values_interchangeable(self):
        with sqlite3.connect(self.root / 'subscriptions.sqlite') as conn:
            conn.executescript("""
                CREATE TABLE parent (code TEXT COLLATE NOCASE PRIMARY KEY);
                CREATE TABLE child (code TEXT COLLATE NOCASE REFERENCES parent(code), amount INTEGER);
                INSERT INTO parent VALUES ('A');
                INSERT INTO child VALUES ('a', 9);
            """)
        for table, columns in {'parent': ['code'], 'child': ['code', 'amount']}.items():
            self.catalog['tables'][f'subscriptions.sqlite::{table}'] = {'columns': columns}
        keys = [key('subscriptions.sqlite', 'child', 'code', 'parent', 'code')]
        result, failed = self.send('subscriptions.sqlite', ['parent', 'child'], keys, 'amount', 'code')
        self.assertTrue(failed, result)
        self.assertIn("ambiguous joined column 'code'", result['content'])
        result, failed = self.send('subscriptions.sqlite', ['parent', 'child'], keys, 'amount', 'child.code')
        self.assertFalse(failed, result)
        self.assertEqual(result['results']['data'], [{'subscriptions.sqlite::child.code': 'a', 'Total': 9}])


if __name__ == '__main__':
    unittest.main()
