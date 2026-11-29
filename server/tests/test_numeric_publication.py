"""Independent arithmetic and publication controls through V2's normal entry points."""
import copy
import json
import sqlite3
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.api.v1.analysis import execute_analysis_plan
from app.api.v1.chat import process_chat_message
from app.api.v1.projects import list_saved_analyses
from app.models.chat import ChatRequest, ClarificationSelection
from app.models.project import DBProject
from app.sandbox.source import SingleSourceInput
from app.sandbox.structured_outputs import verify_exports
from app.storage.sqlite.session import Base
from test_catalog_neutrality import Offline


class NumericPublication(Offline):
    def setUp(self):
        super().setUp()
        self.engine = create_engine('sqlite:///'+str(self.root/'history.db'))
        self.addCleanup(self.engine.dispose)
        Base.metadata.create_all(self.engine)
        with Session(self.engine) as db:
            db.add(DBProject(id='m2',name='Audit'))
            db.commit()
        self.database = self.root/'harvest.sqlite'
        self.source = 'harvest.sqlite::lots'
        self.maximum = 2**53-1
        with sqlite3.connect(self.database) as sql:
            sql.executescript(f"""
                CREATE TABLE lots(id INTEGER PRIMARY KEY, zone TEXT, code TEXT, reading,
                    positive INTEGER, negative INTEGER, conserved INTEGER, factor INTEGER, day TEXT,
                    weight INTEGER, volume INTEGER);
                INSERT INTO lots VALUES
                  (1,'Coast','010','3',9223372036854775807,-9223372036854775808,{self.maximum},2,'2025-01-03',7,5),
                  (2,'Coast','20',5,1,-1,0,1,'2025-01-03',0,0),
                  (3,'Range','20',NULL,NULL,NULL,NULL,1,'2025-02-01',13,8);
            """)
            columns = [row[1] for row in sql.execute('PRAGMA table_info(lots)')]
        self.catalog['tables'][self.source] = self.profiles[self.source] = {
            'columns':columns,'documented_semantics':{'units':{'weight':'kg','volume':'L'}}}

    def aggregate(self, column='weight', operation='sum', source=None, **parameters):
        fields = parameters.pop('measure_fields',{})
        return {'source':{'tables':[source or self.source]},
                'outputs':[{'id':'report','kind':'aggregation','parameters':{
                    'measures':[{'id':'metric','column':column,'operation':operation,'label':'Value',**fields}],
                    **parameters}}],
                'chart_scope':{'preference':'disabled'}}

    def send(self, plan, question='Calculate the requested result.', *, approved=None, selected=None, calls=1, **envelope):
        draft = {'intent':'SIMPLE','analysis_plan':plan,**envelope}
        with Session(self.engine) as db, patch('app.llm.client.OllamaClient.call_model',
                                               return_value=json.dumps(draft)) as model:
            result,_=process_chat_message(ChatRequest(project_id='m2',dataset_id=selected or self.source,
                message=question,authorized_analysis=approved),db,lambda _:None)
        self.assertEqual(model.call_count,calls)
        return result

    def choose(self, result):
        with Session(self.engine) as db, patch('app.llm.client.OllamaClient.call_model') as model:
            response,_=process_chat_message(ClarificationSelection(project_id='m2',
                clarification_id=result['id'],option_id='run_report'),db,lambda _:None)
        model.assert_not_called()
        return response

    def reject(self, result, description):
        self.assertIn(result['analysis_status'],('failed','incomplete','unsupported'))
        self.assertIn(description,result['content'])
        self.assertFalse(result.get('analysis_package',{}).get('tables'))
        self.assertFalse(result.get('analysis_package',{}).get('charts'))

    def saved_table(self, result):
        with Session(self.engine) as db:
            record = next(entry for entry in list_saved_analyses('m2',db) if entry['id']==result['id'])
        return record['analysisPackage']['tables'][0]['result']

    def test_sqlite_storage_and_overflow_preserve_counts_and_reopened_exact_safe_integer(self):
        with sqlite3.connect(self.database) as sql:
            self.assertEqual(sql.execute('SELECT typeof(code),typeof(reading) FROM lots ORDER BY id').fetchall(),
                             [('text','text'),('text','integer'),('text','null')])
            expected = sql.execute('SELECT zone,COUNT(code) FROM lots GROUP BY zone').fetchall()
            exact = sql.execute('SELECT SUM(conserved) FROM lots').fetchone()[0]
        for column in ('code','reading'):
            self.reject(self.send(self.aggregate(column)), 'Arithmetic requires numeric values')
        for column in ('negative','positive'):
            for groups in ([],['zone']):
                self.reject(self.send(self.aggregate(column,group_by=groups)), '64-bit integer range')
        result = self.send(self.aggregate('code',operation='count',group_by=['zone']))
        self.assertEqual([tuple(row.values()) for row in result['results']['data']],expected)
        result = self.send(self.aggregate('conserved'))
        self.assertEqual(result['analysis_status'],'complete',result['content'])
        stored = self.saved_table(result)['data'][0]['Value']
        self.assertIs(type(stored),int)
        self.assertEqual(stored,exact)
        self.reject(self.send(self.aggregate('positive',operation='max')), 'viewer can display safely')

    def test_intermediate_overflow_and_compatibility_direct_route(self):
        with sqlite3.connect(self.database) as sql:
            sql.execute('UPDATE lots SET positive=0 WHERE positive IS NULL')
        expression={'op':'multiply','args':[{'column':'positive'},{'column':'factor'},{'value':0}]}
        calendar={'date_column':'day','years':[2025],'grain':'month',
                  'metric':{'name':'Value','aggregation':'sum','expression':expression}}
        plan={'source':{'tables':[self.source]},'outputs':[{'id':'report','kind':'calendar_aggregate',
               'parameters':calendar}],'chart_scope':{'preference':'disabled'}}
        self.reject(self.send(plan,approved=plan),'64-bit integer range')
        with Session(self.engine) as db:
            for key,p in [('calendar_aggregate',calendar),('monthly_revenue',{
                    'year':2025,'date_column':'day','unit_price_column':'positive',
                    'quantity_column':'factor','discount_column':'volume'})]:
                if key=='monthly_revenue':
                    # Use a valid zero discount to reach the guarded product.
                    with sqlite3.connect(self.database) as sql:
                        sql.execute('UPDATE lots SET volume=0')
                with self.assertRaises(HTTPException) as error:
                    execute_analysis_plan({'dataset_id':self.source,'plan':{key:p}},db)
                self.assertEqual(error.exception.status_code,400)
                self.assertIn('64-bit integer range',error.exception.detail)

    def test_csv_and_json_preserve_large_integer_and_refuse_lossy_real_sum(self):
        for filename, content in [
            ('plots.csv','lot,value\nA,9007199254740993\nB,1.25\n'),
            ('plots.json','[{"lot":"A","value":9007199254740993},{"lot":"B","value":1.25}]'),
        ]:
            (self.root/filename).write_text(content)
            self.profiles[filename]=self.catalog['tables'][filename]={'columns':['lot','value']}
            result=self.send(self.aggregate('value',source=filename),selected=filename)
            self.reject(result,'lose an exact integer')

    def test_python_export_checks_numeric_identity_and_unit_evidence(self):
        source=SingleSourceInput(self.source)
        fields=self.aggregate()['outputs'][0]['parameters']
        export={'id':'report','plan':{'tool':'aggregation','parameters':fields},
                'result':{'columns':['Value'],'data':[{'Value':20.000000001}]}}
        with self.assertRaisesRegex(ValueError,'numeric values differ'):
            verify_exports([export],source)
        export['result']['data'][0]['Value']=20
        verified,=verify_exports([export],source)
        self.assertEqual(verified['result']['unit_evidence']['Value']['basis'],'documentation')
        export['plan']['parameters']['measures'][0].update(unit='g',divide_by=.001)
        with self.assertRaisesRegex(ValueError,'scope needs a supported typed analysis'):
            verify_exports([export],source)

    def test_units_require_source_evidence_and_confirmed_conversion_survives_reopening(self):
        documented=self.send(self.aggregate())
        self.assertEqual(documented['results']['units'],{'Value':'kg'})
        self.assertEqual(documented['results']['unit_evidence']['Value']['sources'],
                         [{'table':self.source,'column':'weight','unit':'kg'}])
        self.assertEqual(self.send(self.aggregate('conserved'))['results']['units'],{})
        self.reject(self.send(self.aggregate(measure_fields={'unit':'L'})), 'conflicts with the documented unit')
        label=self.send(self.aggregate('conserved',measure_fields={'unit':'kg'}))
        self.assertEqual(label['analysis_status'],'clarification')
        self.assertNotIn('results',label)
        conversion=self.aggregate(measure_fields={'unit':'g','divide_by':.001},group_by=['zone'])
        conversion['chart_scope']['preference']='required'
        pending=self.send(conversion)
        self.assertEqual(pending['analysis_status'],'clarification')
        self.assertIn('0.001',pending['content'])
        result=self.choose(pending)
        self.assertEqual(result['analysis_status'],'complete',result['content'])
        self.assertEqual(result['results']['data'],[{'zone':'Coast','Value':7000.0},{'zone':'Range','Value':13000.0}])
        stored=self.saved_table(result)
        self.assertEqual(stored['units'],{'Value':'g'})
        self.assertEqual(stored['unit_evidence']['Value']['conversion'],{'operation':'divide','divisor':.001})
        self.assertEqual(stored['unit_evidence']['Value']['authority'],'confirmed_choice')
        self.assertEqual(result['analysis_package']['scope_authority'],'confirmed_choice')
        self.assertEqual(result['analysis_package']['charts'][0]['table_id'],
                         result['analysis_package']['tables'][0]['id'])
        self.assertNotIn('unit_evidence',self.send(self.aggregate(operation='count'))['results'])
        derived=self.aggregate(derived_measures=[{'name':'combined','expression':{'op':'add',
            'args':[{'column':'metric'},{'column':'other'}]}}])
        derived['outputs'][0]['parameters']['measures'].append({'column':'volume','id':'other',
            'operation':'sum','label':'Capacity'})
        self.reject(self.send(derived,approved=derived),'incompatible')
        mixed_units={'date_column':'day','years':[2025],'grain':'month','metric':{
            'name':'Value','aggregation':'sum','expression':{'op':'add',
                'args':[{'column':'weight'},{'column':'volume'}]}}}
        with Session(self.engine) as db, self.assertRaises(HTTPException) as error:
            execute_analysis_plan({'dataset_id':self.source,'plan':{'calendar_aggregate':mixed_units}},db)
        self.assertIn('incompatible documented operand units',error.exception.detail)

    def test_unrequested_filter_cannot_publish_and_followups_keep_independent_scope(self):
        full=self.aggregate()
        narrowed=self.aggregate(filters=[{'column':'zone','operator':'==','value':'Coast'}])
        with sqlite3.connect(self.database) as sql:
            total=sql.execute('SELECT SUM(weight) FROM lots').fetchone()[0]
            subset=sql.execute("SELECT SUM(weight) FROM lots WHERE zone='Coast'").fetchone()[0]
        with patch('app.services.planned_analysis.run',side_effect=AssertionError('No calculation before confirmation')):
            suspect=self.send(narrowed,'Sum weight across all lots.')
        self.assertEqual(suspect['analysis_status'],'clarification')
        self.assertIn('Coast',suspect['content'])
        self.assertNotIn('results',suspect)
        self.reject(self.send(narrowed,approved=full),'differs from the user-authorized')
        approved_choice=self.choose(self.send(narrowed,'Sum weight for Coast.'))
        self.assertEqual(approved_choice['results']['source_observation_count'],2)
        self.assertEqual(approved_choice['results']['data'],[{'Value':subset}])
        base=self.send(narrowed,'Sum weight for Coast.',approved=narrowed)
        self.assertEqual(base['results']['data'],[{'Value':subset}])
        changed=copy.deepcopy(narrowed)
        changed['outputs'][0]['parameters']['filters'][0]['value']='Range'
        follow=self.send(changed,'Show the same report.',context_action='inherit',reference_message_id=base['id'],
                         changed_fields=['outputs.report.parameters.filters.0.value'])
        self.assertEqual(follow['analysis_status'],'clarification')
        self.assertIn('Range',follow['content'])
        self.assertNotIn('results',follow)
        self.reject(self.send(changed,'Show the same report.',context_action='inherit',
                              reference_message_id=base['id'],changed_fields=[],calls=2),'undeclared field')
        standalone=self.send(full,'Sum weight across all lots.',context_action='standalone')
        self.assertEqual(standalone['results']['source_observation_count'],3)
        self.assertEqual(standalone['results']['data'],[{'Value':total}])
        with self.assertRaises(HTTPException) as error:
            self.choose(follow)
        self.assertEqual(error.exception.status_code,409)

    def test_structured_scope_rejects_changes_to_source_measures_grouping_dates_and_limits(self):
        ranking=self.aggregate(group_by=['zone'],sort_by='metric',ascending=False,limit=2)
        calendar={'source':{'tables':[self.source]},'outputs':[{'id':'report','kind':'calendar_aggregate',
            'parameters':{'date_column':'day','grain':'month','years':[2025],
                          'metric':{'name':'Lots','aggregation':'count'}}}]}
        changed_source=copy.deepcopy(ranking)
        changed_source['source']['tables']=['harvest.sqlite::alternate']
        cases=[(changed_source,ranking)]
        for key,value in [('group_by',[]),('limit',1),('measures',
                          self.aggregate('volume')['outputs'][0]['parameters']['measures'])]:
            changed=copy.deepcopy(ranking)
            changed['outputs'][0]['parameters'][key]=value
            cases.append((changed,ranking))
        changed=copy.deepcopy(calendar)
        changed['outputs'][0]['parameters']['years']=[2024]
        cases.append((changed,calendar))
        for draft,scope in cases:
            with self.subTest(draft=draft):
                self.reject(self.send(draft,approved=scope),'differs from the user-authorized')
