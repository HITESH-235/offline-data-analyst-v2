"""M2C audit replays through normal backend chat, with controlled drafts."""
from contextlib import closing
from copy import deepcopy
import json
import sqlite3
from unittest.mock import patch

from app.analysis.operations import ContractError, validate_plan
from app.analysis.repair_semantics import normalize_metric_draft
from test_dataset_context import DatasetContextRoutes


class MetricReviewCorrections(DatasetContextRoutes):
    def setUp(self):
        super().setUp()
        path = self.root/'orchard.sqlite'
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript("""
                CREATE TABLE ledger(voucher TEXT PRIMARY KEY, gross INTEGER, surplus INTEGER);
                CREATE TABLE browse_only(note TEXT);
                INSERT INTO ledger VALUES ('Q1',80,18),('Q2',60,11),('Q3',50,4);
            """)
            self.expected = db.execute('SELECT SUM(surplus),SUM(gross) FROM ledger').fetchone()
        self.uploaded = self.upload('first',path)
        self.table = self.uploaded['id']+'::ledger'
        self.revision = self.replace('first',self.uploaded,{'version':1,'tables':{'ledger':{'columns':{
            column:{'unit':self.claim('USD')} for column in ('surplus','gross')}}},'metrics':{
            'operating_surplus':{'table':'ledger','aliases':['profit'],'definition':self.claim('Revenue less operating costs'),
                'measure':{'id':'total','column':'surplus','operation':'sum','label':'Operating profit'}},
            'gross_revenue':{'table':'ledger','definition':self.claim('Gross revenue'),
                'measure':{'id':'total','column':'gross','operation':'sum','label':'Gross revenue'}}}})

    def draft(self, column='surplus', label='Gross revenue'):
        return {'intent':'SIMPLE','analysis_plan':{'source':{'tables':[self.table]},'outputs':[
            {'id':'row','kind':'aggregation','parameters':{'measures':[
                {'id':'m','column':column,'operation':'sum','label':label}]}}]}}

    def send(self, question, *drafts, **fields):
        self.model.reset_mock()
        self.model.side_effect = iter(map(json.dumps,drafts))
        status, answer = self.request('POST','/chat/message',{'project_id':'first',
            'database_id':self.uploaded['id'],'message':question,**fields})
        self.assertEqual(status,200,answer)
        self.assertEqual(self.model.call_count,len(drafts),answer)
        return answer

    def test_reopened_operating_profit_is_bound_to_documentation(self):
        self.assertEqual(self.expected,(33,190))
        answer = self.send('Show profit',self.draft())
        self.assertEqual(answer['analysis_status'],'complete',answer)
        self.assertIn('Operating profit: 33 USD',answer['content'])
        self.assertEqual(answer['results']['data'],[{'Operating profit':33}])
        self.assertEqual(answer['results']['units'],{'Operating profit':'USD'})
        self.assertEqual(answer['results']['documented_metric']['context_revision'],self.revision)
        self.assertEqual(answer['analysis_plan']['outputs'][0]['parameters']['measures'][0]['label'],'Operating profit')
        gross = self.send('sum gross',self.draft('gross','Operating profit'))
        self.assertEqual(gross['results']['data'],[{'Gross revenue':190}])
        saved = {entry['id']:entry for entry in self.request('GET','/projects/first/analyses')[1]}
        for report in (answer,gross):
            self.assertEqual(saved[report['id']]['result'],report['results'])
        wrong = self.draft('gross','Operating profit')
        with patch('app.services.planned_analysis.execute') as execute:
            denied = self.send('Show profit',wrong,wrong)
            execute.assert_not_called()
        self.assertEqual(denied['analysis_status'],'incomplete')
        self.assertFalse(denied.get('results'))
        self.assertFalse(denied['analysis_package']['charts'])

    def test_equivalent_first_draft_and_repair_keep_presentation(self):
        draft = self.draft()
        draft['presentation'] = {'table_requested':True,'table_in_chat':True}
        plan = draft['analysis_plan']
        plan['chart_scope'] = {'preference':'automatic','top_n':None}
        params=plan['outputs'][0]['parameters']
        params.update(ascending=None,sort_by=None,limit=None)
        result = self.send('Show profit',draft)
        self.assertEqual(result['analysis_status'],'complete',result)
        self.assertTrue(result['planner_diagnostics'][0]['accepted'])
        self.assertEqual(result['analysis_plan']['presentation'],draft['presentation'])
        self.assertEqual(result['results']['data'],[{'Operating profit':33}])
        rejected = deepcopy(draft)
        rejected['analysis_plan']['outputs'][0]['parameters']['unknown'] = True
        result = self.send('Show profit',rejected,draft)
        self.assertEqual(result['analysis_status'],'complete',result)
        self.assertEqual([attempt['accepted'] for attempt in result['planner_diagnostics']],[False,True])
        self.assertEqual(result['analysis_plan']['presentation'],draft['presentation'])

    def test_ranking_and_explicit_presentation_survive(self):
        draft = self.draft()
        plan = draft['analysis_plan']
        plan['outputs'][0]['parameters'].update(group_by=['voucher'],sort_by='m',ascending=False,limit=2)
        plan['chart_scope'] = {'preference':'required','top_n':5}
        draft['presentation'] = {'table_in_chat':True,'table_requested':True}
        approved = validate_plan(normalize_metric_draft(draft))['analysis_plan']
        result = self.send('Show profit',draft,authorized_analysis=approved)
        self.assertEqual(result['analysis_status'],'complete',result)
        self.assertEqual(result['results']['data'],[{'voucher':'Q1','Operating profit':18},{'voucher':'Q2','Operating profit':11}])
        saved = self.request('GET','/projects/first/analyses')[1][0]
        chart, = saved['analysisPackage']['charts']
        self.assertEqual(chart['specification']['y'],'Operating profit')
        self.assertEqual(saved['analysisPackage']['chart_scope'],plan['chart_scope'])
        self.assertTrue(saved['analysisPackage']['presentation']['table_in_chat'])
        for field, value in [('ascending',None),('ascending','descending'),('top_n',None),('top_n',7),
                             ('conflict',True)]:
            broken = deepcopy(draft)
            if field=='ascending':
                broken['analysis_plan']['outputs'][0]['parameters'][field] = value
            elif field=='top_n':
                broken['analysis_plan']['chart_scope'][field] = value
            else:
                broken['analysis_plan']['presentation'] = {'table_in_chat':False}
            with self.subTest(field=field,value=value), self.assertRaises(ContractError):
                normalize_metric_draft(broken)

    def test_colliding_documented_label_stops_before_execution(self):
        draft = self.draft()
        # A documented label may not replace an existing group heading.
        draft['analysis_plan']['outputs'][0]['parameters']['group_by'] = ['voucher']
        document = self.request('GET', self.context_path('first',self.uploaded))[1]['document']
        document['metrics']['operating_surplus']['measure']['label'] = 'voucher'
        self.replace('first',self.uploaded,document)
        with patch('app.services.planned_analysis.execute') as execute:
            result = self.send('Show profit',draft)
            execute.assert_not_called()
        self.assertEqual(result['analysis_status'],'incomplete')
        self.assertFalse(result.get('results'))
