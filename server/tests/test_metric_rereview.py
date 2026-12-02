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

    def test_explicit_gross_sum_reopens_without_a_model_supplied_business_label(self):
        path = self.context_path('first',self.uploaded)
        document = self.request('GET',path)[1]['document']
        del document['metrics']['gross_revenue']
        revision = self.replace('first',self.uploaded,document)

        result = self.send('sum gross',self.draft('gross','Operating profit'))
        self.assertEqual(result['analysis_status'],'complete',result)
        self.assertIn('Sum of gross: 190 USD',result['content'])
        reopened, = self.request('GET','/projects/first/analyses')[1]
        self.assertEqual(reopened['result'],result['results'])
        self.assertEqual(reopened['result']['data'],[{'Sum of gross':self.expected[1]}])
        self.assertEqual(reopened['result']['units'],{'Sum of gross':'USD'})
        evidence = reopened['result']['documented_metric']
        self.assertEqual((evidence['source_table'],evidence['column'],evidence['operation']),
                         (self.table,'gross','sum'))
        self.assertEqual(evidence['label'],'Sum of gross')
        self.assertIsNone(evidence['label_metric_id'])
        self.assertEqual(evidence['context_revision'],revision)
        self.assertEqual(reopened['datasetContext']['datasets'][self.uploaded['id']],revision)
        self.assertNotIn('Operating profit',json.dumps(reopened))

    def test_explicit_mean_binds_every_output_and_the_reopened_chart(self):
        path = self.root/'cargo.sqlite'
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript("""
                CREATE TABLE loads(compartment TEXT, payload_kg INTEGER, "Mean of payload_kg" TEXT);
                INSERT INTO loads VALUES ('Cabin',8,'Left'), ('Cabin',16,'Right'), ('Hold',30,'Center');
            """)
            total, = db.execute('SELECT AVG(payload_kg) FROM loads').fetchone()
            grouped = db.execute('SELECT compartment, AVG(payload_kg) FROM loads GROUP BY compartment').fetchall()
        upload = self.upload('first',path)
        table, = upload['tables']
        self.replace('first',upload,{'version':1,'tables':{'loads':{'columns':{
            'payload_kg':{'unit':self.claim('kg')}}}}})

        draft = self.draft('payload_kg','Operating profit')
        plan = draft['analysis_plan']
        plan['source'] = {'tables':[table]}
        plan['outputs'][0]['parameters']['measures'][0]['operation'] = 'mean'
        breakdown = deepcopy(plan['outputs'][0])
        breakdown['id'] = 'by_compartment'
        breakdown['parameters']['group_by'] = ['compartment']
        breakdown['parameters']['measures'][0]['label'] = 'Incorrect heading'
        plan['outputs'].append(breakdown)
        plan['chart_scope'] = {'preference':'required'}

        result = self.send('mean payload_kg',draft,database_id=upload['id'],authorized_analysis=plan)
        self.assertEqual(result['analysis_status'],'complete',result)
        saved, = self.request('GET','/projects/first/analyses')[1]
        package = saved['analysisPackage']
        self.assertEqual(package,result['analysis_package'])
        overall, by_compartment = package['tables']
        label = 'Mean of payload_kg'
        self.assertEqual(overall['result']['data'],[{label:total}])
        self.assertEqual(sorted(tuple(row.values()) for row in by_compartment['result']['data']),grouped)
        for item in (overall,by_compartment):
            self.assertEqual(item['result']['units'],{label:'kg'})
            self.assertEqual(item['result']['documented_metric']['label'],label)
        chart, = package['charts']
        self.assertEqual(chart['table_id'],by_compartment['id'])
        self.assertEqual((chart['specification']['x'],chart['specification']['y']),('compartment',label))
        self.assertNotIn('Incorrect heading',json.dumps(saved))

        collision = deepcopy(draft)
        collision['analysis_plan']['outputs'] = [deepcopy(breakdown)]
        collision['analysis_plan']['outputs'][0]['parameters']['group_by'] = [label]
        with patch('app.services.planned_analysis.execute') as execute:
            denied = self.send('mean payload_kg',collision,database_id=upload['id'])
            execute.assert_not_called()
        self.assertEqual(denied['analysis_status'],'incomplete')
        self.assertFalse(denied.get('results'))
        self.assertEqual([item['id'] for item in self.request('GET','/projects/first/analyses')[1]],[saved['id']])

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

    def test_documented_metric_prompt_binds_explicit_chart_preference(self):
        charted=self.draft('surplus','Model label')
        charted['analysis_plan']['outputs'][0]['parameters']['group_by']=['voucher']
        charted['analysis_plan']['chart_scope']={'preference':'required'}
        authorized=validate_plan(normalize_metric_draft(charted))['analysis_plan']
        result=self.send('Show profit by voucher with a chart',charted,
                         authorized_analysis=authorized)
        self.assertEqual(result['analysis_status'],'complete',result)
        contract=self.model.call_args.kwargs['system_prompt']
        self.assertIn('only tables required by its formula or requested fields',contract)
        self.assertIn('do not add sibling tables merely because they are related',contract)
        self.assertIn('required when a chart is explicitly requested',contract)
        self.assertIn('disabled when explicitly declined, and automatic only when silent',contract)
        self.assertEqual(result['analysis_plan']['chart_scope']['preference'],'required')
        self.assertEqual(len(result['analysis_package']['charts']),1)
        self.assertEqual(result['analysis_package']['charts'][0]['specification']['y'],
                         'Operating profit')

        no_chart=deepcopy(charted)
        no_chart['analysis_plan']['chart_scope']={'preference':'disabled'}
        authorized=validate_plan(normalize_metric_draft(no_chart))['analysis_plan']
        result=self.send('Show profit by voucher with no chart',no_chart,
                         authorized_analysis=authorized)
        self.assertEqual(result['analysis_status'],'complete',result)
        self.assertEqual(result['analysis_plan']['chart_scope']['preference'],'disabled')
        self.assertFalse(result['analysis_package']['charts'])

    def test_null_chart_limit_normalizes_only_without_a_chart_ranking(self):
        scalar = self.draft()
        scalar['analysis_plan']['chart_scope'] = {'preference': 'automatic', 'top_n': None}
        result = self.send('Show profit', scalar)
        self.assertEqual(result['analysis_status'], 'complete')
        self.assertEqual(result['results']['data'], [{'Operating profit': 33}])
        saved, = self.request('GET', '/projects/first/analyses')[1]
        self.assertFalse(saved['analysisPackage']['charts'])
        self.assertEqual(saved['result']['data'], result['results']['data'])

        grouped = deepcopy(scalar)
        grouped['analysis_plan']['outputs'][0]['parameters']['group_by'] = ['voucher']
        grouped['analysis_plan']['chart_scope']['preference'] = 'required'
        with patch('app.services.planned_analysis.execute') as execute:
            rejected = self.send('Show profit by voucher with a chart', grouped)
            execute.assert_not_called()
        self.assertEqual(rejected['analysis_status'], 'incomplete')
        self.assertIn('default Top 10', rejected['planner_diagnostics'][0]['error'])
        self.assertFalse(rejected['analysis_package']['charts'])
        self.assertEqual([item['id'] for item in self.request('GET', '/projects/first/analyses')[1]],
                         [saved['id']])

        for invalid in (True, '5', 5.5, 0, 7, 21, [], {}):
            grouped['analysis_plan']['chart_scope']['top_n'] = invalid
            with self.subTest(value=invalid), self.assertRaises(ContractError):
                normalize_metric_draft(grouped)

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
