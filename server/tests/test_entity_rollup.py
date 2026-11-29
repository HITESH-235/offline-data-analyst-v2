"""Offline verification of the typed rollup through chat and saved reports."""
import copy
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.analysis.operations import ContractError, execute, guard_repair, matches, validate
from app.api.v1.chat import process_chat_message
from app.api.v1.projects import list_saved_analyses
from app.core.config import settings
from app.models.chat import ChatRequest
from app.models.project import DBProject
from app.services.metadata_service import MetadataService
from app.storage.sqlite.session import Base

INVOICE_QUESTION = ('For every invoice, give its billed USD amount alongside the sum of its collected USD payments '
                    'in a single table. Include invoices with no payments and report their collected amount as zero. No chart.')
ASSET_QUESTION = ('For every active asset, show the insured value in EUR, total approved labor charges in EUR, '
                  'and total parts costs in EUR from 2025. Sum each child source separately by asset. '
                  'For labor, show zero if there are no approved rows, skip missing amounts, and leave the total undefined '
                  'if all approved amounts are missing. For parts, leave the total undefined if there are no 2025 rows '
                  'or if any matching amount is missing. Return one table and a bar chart of approved labor charges by asset.')
INVOICES = """
CREATE TABLE invoices(invoice_ref TEXT PRIMARY KEY, region TEXT, billed_usd INTEGER, issued_on TEXT);
CREATE TABLE payments(receipt_ref TEXT PRIMARY KEY, invoice_link TEXT REFERENCES invoices(invoice_ref),
                      collected_usd INTEGER, received_on TEXT);
INSERT INTO invoices VALUES ('Q1','Harbor',140,'2025-01-01'),('Q2','Dunes',190,'2025-02-03'),
 ('Q3','Harbor',160,'2025-05-09'),('Q4','Dunes',71,'2025-08-12'),('Q5','Lagoon',500,'2024-12-31');
INSERT INTO payments VALUES ('R1','Q1',45,'2025-01-01'),('R2','Q1',45,'2025-01-02'),
 ('R3','Q2',76,'2025-03-06'),('R4','Q2',35,'2025-05-12'),('R5','Q3',62,'2025-12-31'),
 ('R6','Q3',999,'2026-01-01'),('R7','Q5',880,'2024-12-31');
"""
ASSETS = """
CREATE TABLE machines(asset_no INTEGER PRIMARY KEY, status TEXT, insured INTEGER);
CREATE TABLE labor(work_ref TEXT PRIMARY KEY, machine INTEGER REFERENCES machines(asset_no), decision TEXT, charge INTEGER);
CREATE TABLE parts(entry_ref INTEGER PRIMARY KEY, asset INTEGER REFERENCES machines(asset_no), posted TEXT, cost INTEGER);
INSERT INTO machines VALUES (101,'active',90),(102,'active',75),(103,'active',60),(104,'inactive',200),(105,'active',30);
INSERT INTO labor VALUES ('L1',101,'approved',12),('L2',101,'approved',12),('L3',101,'approved',NULL),
 ('L4',101,'draft',100),('L5',102,'approved',NULL),('L6',104,'approved',80),('L7',105,'approved',8);
INSERT INTO parts VALUES (1,101,'2025-01-02',5),(2,101,'2025-05-01',7),(3,102,'2025-05-01',9),
 (4,102,'2025-05-02',NULL),(5,104,'2025-05-01',100),(6,105,'2026-01-01',200);
"""
INVOICE_SQL = """
WITH collections AS (
 SELECT invoice_link, SUM(collected_usd) AS amount, COUNT(*) AS records FROM payments GROUP BY invoice_link
)
SELECT invoice_ref,billed_usd,CASE WHEN records IS NULL THEN 0 ELSE amount END
FROM invoices LEFT JOIN collections ON invoice_link=invoice_ref ORDER BY invoice_ref
"""
ASSET_SQL = """
WITH wages AS (
 SELECT machine,SUM(charge) AS amount,COUNT(*) AS records FROM labor WHERE decision='approved' GROUP BY machine
), materials AS (
 SELECT asset,CASE WHEN COUNT(*)=COUNT(cost) THEN SUM(cost) END AS amount
 FROM parts WHERE posted>='2025-01-01' AND posted<'2026-01-01' GROUP BY asset
)
SELECT asset_no,insured,CASE WHEN wages.records IS NULL THEN 0 ELSE wages.amount END,materials.amount
FROM machines LEFT JOIN wages ON machine=asset_no LEFT JOIN materials ON asset=asset_no
WHERE status='active' ORDER BY asset_no
"""
INVOICE_EXPECTED = [('Q1',140,90),('Q2',190,111),('Q3',160,1061),('Q4',71,0),('Q5',500,880)]
ASSET_EXPECTED = [(101,90,24,12),(102,75,None,None),(103,60,0,None),(105,30,8,None)]


def value(column, label, unit):
    return dict(column=column,label=label,unit=unit)


def edge(child, fk, parent, key):
    return dict(from_table=child,from_column=fk,to_table=parent,to_column=key)


def invoice_plan():
    parent='wharf_ledger.sqlite::invoices'
    return dict(parent_table=parent,entity_key='invoice_ref',parent_values=[value('billed_usd','Billed','USD')],
                children=[dict(table='wharf_ledger.sqlite::payments',foreign_key='invoice_link',no_match='zero',
                               missing_amounts='ignore',**value('collected_usd','Collected','USD'))])


def asset_plan():
    return dict(parent_table='plant.sqlite::machines',entity_key='asset_no',
                filters=[dict(column='status',operator='==',value='active')],
                parent_values=[value('insured','Insured','EUR')],chart_measure='Approved labor',
                children=[dict(table='plant.sqlite::labor',foreign_key='machine',no_match='zero',missing_amounts='ignore',
                               filters=[dict(column='decision',operator='==',value='approved')],
                               **value('charge','Approved labor','EUR')),
                          dict(table='plant.sqlite::parts',foreign_key='asset',no_match='null',missing_amounts='propagate',
                               filters=[dict(column='posted',operator=op,value=day,value_type='date',date_part='date')
                                        for op,day in [('>=','2025-01-01'),('<','2026-01-01')]],
                               **value('cost','2025 parts','EUR'))])


class EntityRollupTest(unittest.TestCase):
    def setUp(self):
        self.root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.catalog={'tables':{},'relationships':[]}
        for name,sql in [('wharf_ledger.sqlite',INVOICES),('plant.sqlite',ASSETS)]:
            self.add_fixture(name,sql)
        self.enterContext(patch.object(settings,'DATASETS_DIR',str(self.root)))
        self.enterContext(patch.object(settings,'WORKSPACE_DIR',str(self.root)))
        self.enterContext(patch.object(MetadataService,'get_catalog_index',return_value=self.catalog))
        self.enterContext(patch.object(MetadataService,'get_profile',side_effect=self.catalog['tables'].get))
        self.enterContext(patch('urllib.request.OpenerDirector.open',side_effect=AssertionError('External calls blocked')))
        self.engine=create_engine('sqlite:///'+str(self.root/'history.db'))
        self.addCleanup(self.engine.dispose)
        Base.metadata.create_all(self.engine)
        with Session(self.engine) as db:
            db.add(DBProject(id='rollup',name='Rollup')); db.commit()

    def add_fixture(self,name,sql):
        with sqlite3.connect(self.root/name) as db:
            db.executescript(sql)
            for table, in db.execute("SELECT name FROM sqlite_schema WHERE type='table'").fetchall():
                full=name+'::'+table
                self.catalog['tables'][full]={'columns':[c[1] for c in db.execute('SELECT * FROM pragma_table_info(?)',(table,))]}
                self.catalog['relationships'] += [edge(full,row[3],name+'::'+row[2],row[4])
                                                   for row in db.execute('SELECT * FROM pragma_foreign_key_list(?)',(table,))]

    def send(self,parameters,question=INVOICE_QUESTION,chart='disabled',source=None,kind='entity_rollup'):
        source=source or {'tables':[parameters['parent_table']]}
        plan={'intent':'SIMPLE','analysis_plan':{'source':source,'outputs':[{'kind':kind,'parameters':parameters}],
              'chart_scope':{'preference':chart},'presentation':{'table_requested':True}}}
        with Session(self.engine) as db, patch('app.llm.client.OllamaClient.call_model',return_value=json.dumps(plan)) as model:
            result,failed=process_chat_message(ChatRequest(project_id='rollup',dataset_id=source['tables'][0],
                                                           message=question,authorized_analysis=plan['analysis_plan']),db,lambda *_:None)
        return result,failed,model.call_count

    def assert_report(self, result, expected, params):
        self.assertEqual(result['analysis_status'],'complete',result['content'])
        package=result['analysis_package']; table,=package['tables']; native=table['result']
        self.assertEqual([tuple(row[c] for c in native['columns']) for row in native['data']],expected)
        self.assertTrue(matches('entity_rollup',table['parameters'],native))
        self.assertEqual(table['parameters'].get('filters',[]),params.get('filters',[]))
        for actual, supplied in zip(table['parameters']['children'],params['children'],strict=True):
            if supplied.get('unit') is None and actual.get('unit'):
                proof=native['unit_evidence'][actual['label']]
                self.assertEqual((proof['basis'],proof['unit']),('documentation',actual['unit']))
            self.assertEqual({k:v for k,v in actual.items() if k!='unit'},
                             {k:v for k,v in supplied.items() if k!='unit'})
        self.assertEqual(table['source']['tables'],[params['parent_table'],*(c['table'] for c in params['children'])])
        self.assertEqual(table['source']['join_keys'],[edge(c['table'],c['foreign_key'],params['parent_table'],params['entity_key'])
                                                       for c in params['children']])
        with Session(self.engine) as db:
            reopened=next(r for r in list_saved_analyses('rollup',db) if r['id']==result['id'])
        self.assertEqual(reopened['analysisPackage'],package)
        self.assertEqual(reopened['calculation'],result['calculation'])
        return native,package

    def test_original_invoice_question_matches_every_sql_row(self):
        with sqlite3.connect(self.root/'wharf_ledger.sqlite') as db:
            expected=db.execute(INVOICE_SQL).fetchall()
        self.assertEqual(expected,INVOICE_EXPECTED)
        self.assertEqual(sum(row[1] for row in expected),1061)
        self.assertEqual(sum(row[2] for row in expected),2142)
        params=invoice_plan()
        result,failed,calls=self.send(params)
        self.assertFalse(failed); self.assertEqual(calls,1)
        native,package=self.assert_report(result,expected,params)
        self.assertEqual(native['units'],{'Billed':'USD','Collected':'USD'})
        self.assertEqual(package['charts'],[])
        self.assertEqual(native['entity_rollup_audit']['children'][0]['unmatched_entities'],1)

    def test_independent_child_filters_equal_values_nulls_and_chart(self):
        with sqlite3.connect(self.root/'plant.sqlite') as db:
            expected=db.execute(ASSET_SQL).fetchall()
        self.assertEqual(expected,ASSET_EXPECTED)
        params=asset_plan()
        result,failed,calls=self.send(params,ASSET_QUESTION,chart='required')
        self.assertFalse(failed); self.assertEqual(calls,1)
        native,package=self.assert_report(result,expected,params)
        labor,parts=native['entity_rollup_audit']['children']
        self.assertEqual((labor['matching_rows'],labor['missing_amount_rows'],labor['unmatched_entities']), (5,2,1))
        self.assertEqual((parts['matching_rows'],parts['missing_amount_rows'],parts['unmatched_entities']), (4,1,2))
        chart,=package['charts']
        self.assertEqual(chart['table_id'],package['tables'][0]['id'])
        self.assertEqual((chart['specification']['x'],chart['specification']['y']),('asset_no','Approved labor'))
        self.assertEqual(native['units'],{'Insured':'EUR','Approved labor':'EUR','2025 parts':'EUR'})
        changed=copy.deepcopy(native); changed['entity_rollup_audit']['children'][0]['unmatched_entities']=0
        self.assertFalse(matches('entity_rollup',params,changed))

    def test_raw_key_projection_only_collapses_with_the_same_identity_and_label(self):
        params=invoice_plan()
        params['parent_values'].extend([
            dict(column='invoice_ref',label='invoice_ref'),
            dict(column='invoice_ref',label='Display reference'),
            dict(column='billed_usd',label='Independent amount',unit='USD'),
        ])
        result, failed, _=self.send(params)
        self.assertFalse(failed,result['content'])
        self.assertEqual(result['results']['columns'],
                         ['invoice_ref','Billed','Display reference','Independent amount','Collected'])
        self.assertTrue(all(row['invoice_ref']==row['Display reference'] and row['Billed']==row['Independent amount']
                            for row in result['results']['data']))

    def test_invoice_difference_uses_staged_totals_including_unmatched_and_negative(self):
        params = invoice_plan()
        params['derived'] = dict(label='Balance', operation='subtract', left='Billed', right='Collected')
        params['chart_measure'] = 'Balance'
        with sqlite3.connect(self.root/'wharf_ledger.sqlite') as db:
            expected = db.execute("""
                WITH totals AS (SELECT invoice_link, SUM(collected_usd) AS collected, COUNT(*) AS n
                                FROM payments GROUP BY invoice_link)
                SELECT invoice_ref,billed_usd,CASE WHEN n IS NULL THEN 0 ELSE collected END,
                       billed_usd - CASE WHEN n IS NULL THEN 0 ELSE collected END
                FROM invoices LEFT JOIN totals ON invoice_ref=invoice_link ORDER BY invoice_ref
            """).fetchall()
        self.assertEqual([row[-1] for row in expected], [50, 79, -901, 71, -380])
        result, failed, calls = self.send(params, 'Report billed less collected for each invoice in USD, including unpaid invoices as zero collected. Chart the difference.', chart='required')
        self.assertFalse(failed, result['content'])
        self.assertEqual(calls, 1)
        native, package = self.assert_report(result, expected, params)
        self.assertEqual(native['units']['Balance'], 'USD')
        self.assertEqual(native['entity_rollup_audit']['derived'], {
            **params['derived'], 'unit': 'USD', 'undefined_entities': 0,
            'operands': [
                dict(label='Billed', source_table=params['parent_table'], source_column='billed_usd', operation='parent_value', unit='USD'),
                dict(label='Collected', source_table=params['children'][0]['table'], source_column='collected_usd', operation='sum', unit='USD'),
            ],
        })
        self.assertEqual(package['charts'][0]['specification']['y'], 'Balance')
        self.assertIn('Billed − Collected', result['content'])
        altered=copy.deepcopy(native)
        altered['entity_rollup_audit']['derived']['left']='Collected'
        self.assertFalse(matches('entity_rollup',params,altered))

    def test_sum_of_two_children_preserves_missing_rules_and_documented_units(self):
        params = asset_plan()
        params['derived'] = dict(label='Maintenance', operation='add', left='Approved labor', right='2025 parts')
        del params['chart_measure']  # Prefer the derived measure when no chart measure is explicit.
        for child in params['children']:
            self.catalog['tables'][child['table']]['documented_semantics'] = {'units': {child['column']: child.pop('unit')}}
        with sqlite3.connect(self.root/'plant.sqlite') as db:
            expected = db.execute("""
                WITH work AS (
                 SELECT machine,SUM(charge) AS amount,COUNT(*) AS n FROM labor WHERE decision='approved' GROUP BY machine
                ), materials AS (
                 SELECT asset,CASE WHEN COUNT(*)=COUNT(cost) THEN SUM(cost) END AS amount
                 FROM parts WHERE posted>='2025-01-01' AND posted<'2026-01-01' GROUP BY asset
                )
                SELECT asset_no,insured,CASE WHEN work.n IS NULL THEN 0 ELSE work.amount END,materials.amount,
                       (CASE WHEN work.n IS NULL THEN 0 ELSE work.amount END) + materials.amount
                FROM machines LEFT JOIN work ON machine=asset_no LEFT JOIN materials ON asset=asset_no
                WHERE status='active' ORDER BY asset_no
            """).fetchall()
        self.assertEqual([row[-1] for row in expected], [36,None,None,None])
        result, failed, calls = self.send(params, 'Add the approved labor and eligible parts totals for each active asset. Chart maintenance cost.', chart='required')
        self.assertFalse(failed, result['content'])
        self.assertEqual(calls, 1)
        native, package = self.assert_report(result, expected, params)
        self.assertEqual(native['units'], {'Insured':'EUR','Approved labor':'EUR','2025 parts':'EUR','Maintenance':'EUR'})
        self.assertEqual(native['entity_rollup_audit']['derived']['undefined_entities'], 3)
        self.assertEqual(package['charts'][0]['specification']['y'], 'Maintenance')

    def test_required_derived_chart_never_substitutes_a_child_chart(self):
        params = asset_plan()
        params['derived'] = dict(label='Maintenance', operation='add', left='Approved labor', right='2025 parts')
        params['chart_measure'] = 'Maintenance'
        params['filters'].append(dict(column='asset_no', operator='>', value=101))
        result, failed, _ = self.send(params, chart='required')
        self.assertTrue(failed)
        self.assertEqual(result['analysis_status'], 'incomplete')
        self.assertEqual(result['analysis_package']['charts'], [])
        self.assertTrue(all(row['Maintenance'] is None for row in result['results']['data']))

    def test_unknown_and_ambiguous_operand_references_are_rejected(self):
        params = invoice_plan()
        params['derived'] = dict(label='Balance', operation='subtract', left='Billed', right='collected_usd')
        with self.assertRaisesRegex(ContractError, 'two distinct exact'):
            validate('entity_rollup', params)
        params['derived']['right'] = 'Collected'
        params['derived']['label'] = ' collected '
        with self.assertRaisesRegex(ContractError, 'distinct and unambiguous'):
            validate('entity_rollup', params)
        params['derived']['label'] = 'Balance'
        plan = {'intent':'SIMPLE','analysis_plan':{'source':{'tables':[params['parent_table']]},
            'outputs':[{'id':'trial','kind':'entity_rollup','parameters':params}]}}
        changed = copy.deepcopy(plan)
        d = changed['analysis_plan']['outputs'][0]['parameters']['derived']
        d['left'], d['right'] = d['right'], d['left']
        with self.assertRaisesRegex(ContractError, 'derived.left'):
            guard_repair(plan, changed)

    def test_unknown_incompatible_and_conflicting_units_block_publication(self):
        params = invoice_plan()
        params['derived'] = dict(label='Balance', operation='subtract', left='Billed', right='Collected')
        child = params['children'][0]
        for unit, reason in [(None,'established unit'),('EUR','incompatible units')]:
            with self.subTest(unit=unit):
                child['unit'] = unit
                result, failed, _ = self.send(params)
                self.assertTrue(failed)
                self.assertIn(reason, result['content'])
                self.assertEqual(result['analysis_package']['tables'], [])
        child['unit'] = 'USD'
        self.catalog['tables'][child['table']]['documented_semantics'] = {'units': {child['column']:'GBP'}}
        result, failed, _ = self.send(params)
        self.assertTrue(failed)
        self.assertIn('documented unit', result['content'])
        self.assertEqual(result['analysis_package']['tables'], [])

    def test_invalid_relationship_and_parent_grain_stop_publication(self):
        p=invoice_plan(); p['children'][0]['foreign_key']='receipt_ref'
        result,failed,_=self.send(p)
        self.assertTrue(failed); self.assertIn('declared foreign key',result['content'])
        self.assertFalse(result.get('analysis_package',{}).get('tables'))
        p=invoice_plan()
        dbname='duplicate.sqlite'
        self.add_fixture(dbname, '''CREATE TABLE base(id TEXT); CREATE TABLE child(ref TEXT REFERENCES base(id), amount INT);
                                   INSERT INTO base VALUES ('same'),('same');''')
        broken=dict(parent_table=dbname+'::base',entity_key='id',children=[
            dict(table=dbname+'::child',foreign_key='ref',column='amount',label='Amount',no_match='zero',missing_amounts='ignore')])
        result,failed,_=self.send(broken)
        self.assertTrue(failed); self.assertIn('declared single-column primary or unique key',result['content'])
        self.assertFalse(result.get('analysis_package',{}).get('tables'))
        with self.assertRaisesRegex(ValueError,'unique and nonnull before filtering'):
            execute('entity_rollup',p,{p['parent_table']:pd.DataFrame({'invoice_ref':['Q1','Q1']}),
                                      p['children'][0]['table']:pd.DataFrame()})

    def test_raw_join_remains_blocked_and_safe_join_still_publishes(self):
        p=invoice_plan(); parent=p['parent_table']; child=p['children'][0]['table']
        source={'tables':[parent,child],'join_keys':[edge(child,'invoice_link',parent,'invoice_ref')]}
        with sqlite3.connect(self.root/'wharf_ledger.sqlite') as db:
            self.assertEqual(db.execute('SELECT SUM(billed_usd) FROM invoices JOIN payments ON invoice_link=invoice_ref').fetchone(),(1480,))
        measures=[dict(id='paid',column='collected_usd',operation='sum',label='Collected',unit='USD')]
        unsafe=[*measures,dict(id='billed',column='billed_usd',operation='sum',label='Billed',unit='USD')]
        result,failed,_=self.send({'measures':unsafe},source=source,kind='aggregation')
        self.assertTrue(failed); self.assertIn('inflate',result['content'])
        self.assertFalse(result.get('analysis_package',{}).get('tables'))
        result,failed,_=self.send({'measures':measures},source=source,kind='aggregation')
        self.assertFalse(failed,result['content'])
        self.assertEqual(result['analysis_package']['tables'][0]['result']['data'],[{'Collected':2142}])
