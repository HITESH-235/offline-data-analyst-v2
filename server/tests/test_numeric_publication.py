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

    def test_measure_reply_cannot_authorize_scope(self):
        coast = self.aggregate('weight', group_by=['zone'],
                               filters=[{'column':'zone','operator':'==','value':'Coast'}])
        coast['chart_scope']['preference'] = 'required'
        def send(question, draft):
            with Session(self.engine) as db, patch('app.llm.client.OllamaClient.call_model',
                                                   return_value=json.dumps(draft)):
                return process_chat_message(ChatRequest(project_id='m2',dataset_id=self.source,
                    message=question),db,lambda _:None)[0]

        initial = send('Sum the measure across every lot.', {
            'intent':'SIMPLE','context_action':'clarify',
            'clarification_options':{'weight':coast,'volume':self.aggregate('volume')},
        })
        self.assertEqual(initial['analysis_status'],'clarification')
        reply = 'Do not run the weight option. I reject the Coast filter.'
        with patch('app.services.planned_analysis.run') as run:
            proposal = send(reply, {'intent':'SIMPLE','context_action':'clarify',
                                    'clarification_reply':{'choice':'weight'}})
        run.assert_not_called()
        self.assertEqual(proposal['analysis_status'],'clarification')
        self.assertIn('Coast',proposal['content'])
        for key in ('results','analysis_package','scope_authority','calculation'):
            self.assertNotIn(key,proposal)
        with Session(self.engine) as db:
            self.assertEqual(list_saved_analyses('m2',db),[])
        with sqlite3.connect(self.database) as sql:
            expected = sql.execute("SELECT SUM(weight) FROM lots WHERE zone='Coast'").fetchone()[0]
        completed = self.choose(proposal)
        self.assertEqual(completed['analysis_status'],'complete',completed['content'])
        self.assertEqual(completed['analysis_package']['scope_authority'],'confirmed_choice')
        self.assertEqual(completed['results']['data'],[{'zone':'Coast','Value':expected}])
        self.assertTrue(completed['analysis_package']['charts'])
        with self.assertRaises(HTTPException) as error:
            self.choose(proposal)
        self.assertEqual(error.exception.status_code,409)

    def test_file_numeric_predicates_use_exact_sqlite_selection(self):
        from app.analysis.filtering import filter_data
        from app.services.dataset_manager import DatasetManager

        boundary = 2**53
        rows = [(1,boundary+1,float(boundary),7),(2,42,42.5,13),
                (3,None,42.5,17),(4,41,None,19),(5,boundary,float(boundary),23)]
        columns = ('id','ival','rval','amount')
        cases = [
            ('rval','==',{'value':boundary+1},'rval=?',(boundary+1,)),
            ('rval','in',{'value':[boundary+1,42.5]},'rval IN (?,?)',(boundary+1,42.5)),
            ('ival','>',{'value':float(boundary)},'ival>?',(float(boundary),)),
            ('ival','<',{'value':41.5},'ival<?',(41.5,)),
            ('ival','==',{'value_column':'rval'},'ival=rval',()),
            ('ival','>',{'value_column':'rval'},'ival>rval',()),
            ('rval','>',{'value_column':'ival'},'rval>ival',()),
        ]
        with sqlite3.connect(':memory:') as sql:
            sql.execute('CREATE TABLE readings(id INT, ival INT, rval REAL, amount INT)')
            sql.executemany('INSERT INTO readings VALUES(?,?,?,?)', rows)
            for name, contents in [
                ('readings.csv',','.join(columns)+'\n'+'\n'.join(','.join(
                    '' if item is None else str(item) for item in row) for row in rows)),
                ('readings.json', json.dumps([dict(zip(columns,row)) for row in rows])),
            ]:
                (self.root/name).write_text(contents)
                self.profiles[name]=self.catalog['tables'][name]={'columns':list(columns)}
                frame=DatasetManager.load_dataset_dataframe(DatasetManager.get_dataset(None,name))
                for column,operator,operand,expression,values in cases:
                    with self.subTest(name=name, predicate=expression, values=values):
                        expected=sql.execute(f'SELECT id,amount FROM readings WHERE {expression} ORDER BY id',
                                             values).fetchall()
                        predicate=dict(column=column,operator=operator,value_type='number',**operand)
                        self.assertEqual(filter_data(frame,[predicate])['id'].tolist(),[row[0] for row in expected])
                        plan=self.aggregate('amount',source=name,filters=[predicate])
                        result=self.send(plan,approved=plan,selected=name)
                        self.assertEqual(result['analysis_status'],'complete',result['content'])
                        self.assertEqual(result['results']['source_observation_count'],len(expected))
                        self.assertEqual(result['results']['data'],
                                         [{'Value':sum(row[1] for row in expected) if expected else None}])

        for name, contents in [
            ('mixed.csv','reading,amount\n9007199254740993,7\n9007199254740992.0,13\n'),
            ('mixed.json','[{"reading":9007199254740993,"amount":7},{"reading":9007199254740992.0,"amount":13}]'),
            ('lossy.csv','reading,amount\n9007199254740993.0,7\n'),
            ('lossy.json','[{"reading":9007199254740993.0,"amount":7}]'),
        ]:
            (self.root/name).write_text(contents)
            self.profiles[name]=self.catalog['tables'][name]={'columns':['reading','amount']}
            plan=self.aggregate('amount',source=name,filters=[
                {'column':'reading','operator':'==','value':boundary+1,'value_type':'number'}])
            result=self.send(plan,approved=plan,selected=name)
            if name.startswith('lossy'):
                self.reject(result,'without losing precision')
            else:
                self.assertEqual(result['analysis_status'],'complete',result['content'])
                self.assertEqual(result['results']['data'],[{'Value':7}])

    def test_calendar_expression_and_comparisons_respect_documented_units(self):
        def plan(kind, parameters):
            return {'source':{'tables':[self.source]},
                    'outputs':[{'id':'report','kind':kind,'parameters':parameters}],
                    'chart_scope':{'preference':'required' if kind=='calendar_aggregate' else 'disabled'}}

        calendar = plan('calendar_aggregate',{'date_column':'day','years':[2025],'grain':'year',
            'metric':{'name':'Scaled weight','aggregation':'sum',
                      'expression':{'op':'multiply','args':[{'column':'weight'},{'value':2}]}}})
        wrong = copy.deepcopy(calendar)
        wrong['outputs'][0]['parameters']['metric']['unit'] = 'L'
        self.reject(self.choose(self.send(wrong)),'conflicts with the documented unit')
        valid = self.choose(self.send(calendar))
        with sqlite3.connect(self.database) as sql:
            expected = sql.execute('SELECT SUM(weight*2) FROM lots').fetchone()[0]
        self.assertEqual(valid['analysis_status'],'complete',valid['content'])
        self.assertEqual(valid['results']['data'],[{'Year':'2025','Scaled weight':expected}])
        self.assertEqual(self.saved_table(valid)['units'],{'Scaled weight':'kg'})

        comparison = {'column':'weight','value_column':'volume','operator':'>','value_type':'number'}
        wrong = plan('comparison_summary',comparison)
        self.reject(self.send(wrong,approved=wrong),'incompatible documented units')
        with Session(self.engine) as db, self.assertRaises(HTTPException) as error:
            execute_analysis_plan({'dataset_id':self.source,'plan':{'comparison_summary':comparison}},db)
        self.assertEqual(error.exception.status_code,400)
        self.assertIn('incompatible documented units',error.exception.detail)

        with sqlite3.connect(self.database) as sql:
            sql.executescript('ALTER TABLE lots ADD COLUMN threshold INTEGER; UPDATE lots SET threshold=5;')
            expected = sql.execute('SELECT SUM(weight>threshold) FROM lots').fetchone()[0]
        profile = self.profiles[self.source]
        profile['columns'].append('threshold')
        profile['documented_semantics']['units']['threshold'] = 'kg'
        result = self.send(plan('comparison_summary',{**comparison,'value_column':'threshold'}))
        self.assertEqual(result['analysis_status'],'complete',result['content'])
        self.assertEqual(result['results']['comparison_audit']['matched_count'],expected)
        self.assertEqual(self.saved_table(result)['units'],{'Matched Percentage':'%'})

    def test_calendar_rejects_unverifiable_composite_unit_after_scope_approval(self):
        with sqlite3.connect(self.database) as sql:
            sql.execute('ALTER TABLE lots ADD COLUMN weight2 INTEGER')
            sql.execute('UPDATE lots SET weight2=weight')
        profile=self.profiles[self.source]
        profile['columns'].append('weight2')
        profile['documented_semantics']['units']['weight2']='kg'
        metric={'name':'Squared weight','aggregation':'sum','unit':'L',
                'expression':{'op':'multiply','args':[{'column':'weight'},{'column':'weight2'}]}}
        calendar={'date_column':'day','years':[2025],'grain':'year','metric':metric}
        plan={'source':{'tables':[self.source]},'outputs':[{'id':'report','kind':'calendar_aggregate',
               'parameters':calendar}],'chart_scope':{'preference':'required'}}

        pending=self.send(plan,'Report summed weight times weight2 for 2025 in liters, with a chart.')
        self.assertEqual(pending['analysis_status'],'clarification')
        self.assertFalse(pending.get('analysis_package',{}).get('charts'))
        rejected=self.choose(pending)
        self.reject(rejected,'composite unit')
        self.assertFalse(rejected.get('analysis_package',{}).get('charts'))
        with Session(self.engine) as db:
            self.assertEqual(list_saved_analyses('m2',db),[])
        profile['documented_semantics']['units'].pop('weight2')
        missing_docs=self.choose(self.send(plan,'Report the calculated result in liters.'))
        self.reject(missing_docs,'Scope confirmation does not establish a formula output unit')
        self.assertFalse(missing_docs.get('analysis_package',{}).get('charts'))
        profile['documented_semantics']['units']['weight2']='kg'
        with Session(self.engine) as db, self.assertRaises(HTTPException) as error:
            execute_analysis_plan({'dataset_id':self.source,'plan':{'calendar_aggregate':calendar}},db)
        self.assertEqual(error.exception.status_code,400)
        self.assertIn('composite unit',error.exception.detail)
        from app.analysis.source_units import bind_units

        # The staged comparison uses the same expression checker on its
        # observations table, independent of the selected population table.
        source={'tables':['population','observations']}
        catalog={'observations':profile}
        parameters={'population_table':'population','observations_table':'observations',
                    'measurement':{**metric,'aggregation':'mean'},
                    'comparison':{'column':'actual','value_column':'expected','value_type':'date'}}
        with self.assertRaisesRegex(ValueError,'composite unit'):
            bind_units('entity_comparison',parameters,source,catalog,user_authority='confirmed_choice')

    def test_raw_plan_predicate_contract(self):
        import asyncio
        from decimal import Decimal
        from app.models.chat import DBChatHistory
        from fastapi import FastAPI
        from app.api.v1.analysis import router as analysis_router
        from app.api.v1.chat import router as chat_router
        from app.storage.sqlite.session import get_db

        app = FastAPI()
        app.include_router(analysis_router)
        app.include_router(chat_router)
        app.dependency_overrides[get_db] = lambda: None

        def post(path, payload):
            sent = []

            async def receive():
                return {'type':'http.request','body':payload.encode(),'more_body':False}

            async def send(message):
                sent.append(message)

            scope = {'type':'http','method':'POST','path':path,
                     'headers':[(b'content-type',b'application/json')],
                     'query_string':b'','scheme':'http','http_version':'1.1','root_path':''}
            asyncio.run(app(scope,receive,send))
            return sent[0]['status'], json.loads(sent[-1]['body'])

        cases = [
            ('==','1.00000000000000001',None),
            ('in','[0.10000000000000001]',None),
            ('>','100000000000000001e-17',None),
            ('==','0.1',[5]),
            ('==','19.99',[6]), ('==','19.990',[6]), ('==','1999e-2',[6]),
            ('==','19.990000000000002',[7]), ('==','2.35',[8]),
            ('==','9223372036854775807.0',[9]), ('==','-9223372036854775808.0',[10]),
            ('==','9007199254740993.0',[4]),
            ('==','9007199254740993',[4]),
            ('==','1',[1]), ('==','1.0',[1]), ('==','1e0',[1]),
            ('==','0.125',[2]), ('in','[0.125,1e0]',[1,2]),
            ('>','0.125',[1,3,4,6,7,8,9]),
        ]

        def insert_token(value, token):
            return json.dumps(value).replace('"raw_token"',token)

        readings = ['1','0.125','9007199254740992.0','9007199254740993','0.1',
                    '19.99','19.990000000000002','2.35','9223372036854775807','-9223372036854775808']
        csv_rows = [f'{i},{token}' for i,token in enumerate(readings,1)]
        json_rows = [f'{{"id":{i},"reading":{token}}}' for i,token in enumerate(readings,1)]
        for source, contents in [
            ('predicates.csv','id,reading\n'+'\n'.join(csv_rows)),
            ('predicates.json','['+','.join(json_rows)+']'),
        ]:
            (self.root/source).write_text(contents)
            self.profiles[source] = self.catalog['tables'][source] = {'columns':['id','reading']}
            for operator, token, ids in cases:
                with self.subTest(source=source,operator=operator,token=token):
                    plan = self.aggregate('reading',operation='count',source=source,group_by=['id'],
                                          filters=[{'column':'reading','operator':operator,
                                                    'value_type':'number','value':'raw_token'}])
                    parameters = plan['outputs'][0]['parameters']
                    if ids is None:
                        plan['chart_scope']['preference'] = 'required'
                    draft = {'intent':'SIMPLE','analysis_plan':plan}
                    raw = insert_token(draft,token)
                    direct = insert_token({'dataset_id':source,'plan':{'aggregation':parameters}},token)
                    status, result = post('/analysis/execute-plan',direct)
                    self.assertEqual(status,400 if ids is None else 200,result)
                    if ids is not None:
                        self.assertEqual([row['id'] for row in result['data']],ids)
                    else:
                        self.assertIn('without changing its value',result['detail'])
                        client_draft = insert_token({'project_id':'m2','dataset_id':source,
                            'message':'Filter readings.','authorized_analysis':plan},token)
                        for endpoint in ('/chat/message','/chat/message/stream'):
                            status, result = post(endpoint,client_draft)
                            self.assertEqual(status,400)
                            self.assertIn('without changing its value',result['detail'])

                    for repair in (False, True):
                        # Malformed JSON exercises the existing repair attempt.
                        replies = ['{',raw] if repair else [raw]
                        with Session(self.engine) as db, patch('app.llm.client.OllamaClient.call_model',
                                side_effect=replies) as model:
                            pending,_ = process_chat_message(ChatRequest(project_id='m2',dataset_id=source,
                                message='Select reading rows and group by ID.'),db,lambda _:None)
                        self.assertEqual(model.call_count,len(replies))
                        if ids is None:
                            self.reject(pending,'without changing its value')
                            self.assertNotIn('clarification',pending['analysis_status'])
                            with Session(self.engine) as db:
                                record = db.get(DBChatHistory,pending['id'])
                                metadata = json.loads(record.metadata_json)
                                self.assertFalse(metadata.get('requested_analysis'))
                                self.assertFalse(metadata.get('unresolved_intent',{}).get('measure_choice'))
                                self.assertFalse(any(entry['id']==pending['id']
                                                     for entry in list_saved_analyses('m2',db)))
                        else:
                            self.assertEqual(pending['analysis_status'],'clarification',pending['content'])
                            result = self.choose(pending)
                            self.assertEqual(result['analysis_status'],'complete',result['content'])
                            self.assertEqual([row['id'] for row in self.saved_table(result)['data']],ids)
                            expected = json.loads(token,parse_float=Decimal)
                            with Session(self.engine) as db:
                                record = db.get(DBChatHistory,result['id'])
                                metadata = json.loads(record.metadata_json,parse_float=Decimal)
                            saved_plan = metadata['analysis_context']['plan']
                            self.assertEqual(saved_plan['outputs'][0]['parameters']['filters'][0]['value'],expected)

    def test_file_numeric_predicates_match_sqlite_for_896_cases(self):
        from app.analysis.filtering import filter_data
        from app.services.dataset_manager import DatasetManager

        boundary=2**53
        rows=[(1,boundary+1,float(boundary),7),(2,42,42.5,13),(3,None,42.5,17),
              (4,41,None,19),(5,boundary,float(boundary),23)]
        literals=[-boundary-1,-boundary,-1,0,1,1.25,42,42.5,boundary-1,boundary,boundary+1,99]
        columns=('id','ival','rval','amount')
        cases=[]
        for column in ('ival','rval'):
            for operator in ('==','!=','>','>=','<','<='):
                for literal in literals:
                    expression=f'{column} {operator} ?'
                    cases.append((column,operator,{'value':literal},expression,(literal,)))
        for left,right in (('ival','rval'),('rval','ival')):
            for operator in ('==','!=','>','>=','<','<='):
                cases.append((left,operator,{'value_column':right},f'{left} {operator} {right}',()))
        for column in ('ival','rval'):
            for left in literals:
                for right in literals:
                    cases.append((column,'in',{'value':[left,right]},f'{column} IN (?,?)',(left,right)))
            cases.append((column,'in',{'value':[]},'0',()))
            cases.append((column,'in',{'value':[literals[0]]},f'{column} IN (?)',(literals[0],)))
        self.assertEqual(len(cases),448)
        total=0
        with sqlite3.connect(':memory:') as sql:
            sql.execute('CREATE TABLE readings(id INT, ival INT, rval REAL, amount INT)')
            sql.executemany('INSERT INTO readings VALUES(?,?,?,?)',rows)
            for name,contents in [
                ('diff.csv',','.join(columns)+'\n'+'\n'.join(','.join(
                    '' if item is None else str(item) for item in row) for row in rows)),
                ('diff.json',json.dumps([dict(zip(columns,row)) for row in rows]))]:
                (self.root/name).write_text(contents)
                self.profiles[name]=self.catalog['tables'][name]={'columns':list(columns)}
                frame=DatasetManager.load_dataset_dataframe(DatasetManager.get_dataset(None,name))
                for column,operator,operand,expression,values in cases:
                    expected=[item[0] for item in sql.execute(
                        f'SELECT id FROM readings WHERE {expression} ORDER BY id',values)]
                    predicate={'column':column,'operator':operator,'value_type':'number',**operand}
                    actual=filter_data(frame,[predicate])['id'].tolist()
                    self.assertEqual(actual,expected,(name,predicate,expected,actual))
                    total+=1
        self.assertEqual(total,896)

    def test_ordinary_csv_decimals_correlate_and_all_null_numeric_filter_is_empty(self):
        from app.analysis.correlation import compute_correlation
        from app.analysis.filtering import filter_data
        from app.services.dataset_manager import DatasetManager
        import math

        (self.root/'correlation.csv').write_text('x,y\n1,2\n1.5,3\n2,4\n,5\n')
        frame=DatasetManager.load_dataset_dataframe(DatasetManager.get_dataset(None,'correlation.csv'))
        self.assertEqual(frame['x'].tolist()[:3],[1,1.5,2])
        self.profiles['correlation.csv']=self.catalog['tables']['correlation.csv']={'columns':['x','y']}
        for columns in (['x','y'],None):
            parameters={'columns':columns} if columns else {}
            plan={'source':{'tables':['correlation.csv']},'outputs':[
                {'id':'matrix','kind':'correlation','parameters':parameters}],
                'chart_scope':{'preference':'required'}}
            response=self.send(plan,selected='correlation.csv')
            self.assertEqual(response['analysis_status'],'complete',response['content'])
            result=self.saved_table(response)['correlation']
            self.assertEqual(result['columns'],['x','y'])
            self.assertEqual(result['source_observation_count'],4)
            self.assertEqual(result['pair_observation_counts'],[[3,3],[3,4]])
            self.assertTrue(math.isclose(result['matrix'][0][1],1.0,abs_tol=1e-12))

        (self.root/'nulls.csv').write_text('reading,amount\n,4\n,8\n')
        self.profiles['nulls.csv']=self.catalog['tables']['nulls.csv']={'columns':['reading','amount']}
        nulls=DatasetManager.load_dataset_dataframe(DatasetManager.get_dataset(None,'nulls.csv'))
        predicate={'column':'reading','operator':'==','value':1.25,'value_type':'number'}
        selected=filter_data(nulls,[predicate])
        self.assertEqual(selected.index.tolist(),[])
        plan=self.aggregate('amount',source='nulls.csv',filters=[predicate])
        pending=self.send(plan,'Sum amount where reading equals 1.25.',selected='nulls.csv')
        result=self.choose(pending)
        self.assertEqual(result['analysis_status'],'complete',result['content'])
        self.assertEqual(result['results']['source_observation_count'],0)
        self.assertEqual(result['results']['data'],[{'Value':None}])

        (self.root/'numeric-text.csv').write_text('code,amount\n010,7\n20,11\nunknown,2\n')
        text_frame=DatasetManager.load_dataset_dataframe(DatasetManager.get_dataset(None,'numeric-text.csv'))
        with self.assertRaisesRegex(ValueError,'nonnumeric'):
            compute_correlation(text_frame,columns=['code','amount'])
        with Session(self.engine) as db, self.assertRaises(HTTPException) as error:
            execute_analysis_plan({'dataset_id':'numeric-text.csv','plan':{'aggregation':{
                'measures':[{'id':'code_total','column':'code','operation':'sum','label':'Code total'}]}}},db)
        self.assertEqual(error.exception.status_code,400)
        self.assertIn('Arithmetic requires numeric values',error.exception.detail)

    def test_pearson_scale_and_undefined_values_in_reopened_chat(self):
        import math

        power = float.fromhex('0x1p+1022')
        large_rows = [(power*n,-power*n) for n in (1,2,3)]
        cases = [
            ('small.csv','1e-100,2e-100\n2e-100,4e-100\n3e-100,6e-100',
             [[1,1],[1,1]],[[3,3],[3,3]]),
            ('large.csv','\n'.join(f'{x:.0f}.0,{y:.0f}.0' for x,y in large_rows),
             [[1,-1],[-1,1]],[[3,3],[3,3]]),
            ('missing.csv','1,2\n2,4\n3,\n,6',
             [[1,1],[1,1]],[[3,2],[2,3]]),
            ('constant.csv','1,4\n2,4\n3,4',
             [[1,None],[None,None]],[[3,3],[3,3]]),
            ('insufficient.csv','1,2\n2,\n,4',
             [[1,None],[None,1]],[[2,1],[1,2]]),
        ]
        for source,rows,matrix,counts in cases:
            (self.root/source).write_text('x,y\n'+rows+'\n')
            self.profiles[source]=self.catalog['tables'][source]={'columns':['x','y']}
            for preference in ('disabled','required'):
                with self.subTest(source=source,chart=preference):
                    plan={'source':{'tables':[source]},'outputs':[{'id':'matrix','kind':'correlation',
                          'parameters':{'columns':['x','y']}}],'chart_scope':{'preference':preference}}
                    response=self.send(plan,selected=source)
                    self.assertEqual(response['analysis_status'],'complete',response['content'])
                    stored=self.saved_table(response)
                    actual=stored['correlation']
                    self.assertEqual(actual,response['results']['correlation'])
                    self.assertEqual(actual['pair_observation_counts'],counts)
                    for observed, expected in zip(actual['matrix'],matrix,strict=True):
                        for coefficient, target in zip(observed,expected,strict=True):
                            if target is None:
                                self.assertIsNone(coefficient)
                            else:
                                self.assertTrue(math.isclose(coefficient,target,rel_tol=1e-12))
                    with Session(self.engine) as db:
                        package=next(item['analysisPackage'] for item in list_saved_analyses('m2',db)
                                     if item['id']==response['id'])
                    self.assertEqual(len(package['charts']),int(preference=='required'))
                    if package['charts']:
                        self.assertEqual(package['charts'][0]['table_id'],package['tables'][0]['id'])

    def test_pearson_arithmetic_failure_never_saves_a_matrix_or_chart(self):
        source='failed.csv'
        (self.root/source).write_text('x,y\n1,2\n2,4\n3,6\n')
        self.profiles[source]=self.catalog['tables'][source]={'columns':['x','y']}
        for preference in ('disabled','required'):
            plan={'source':{'tables':[source]},'outputs':[{'id':'matrix','kind':'correlation',
                  'parameters':{'columns':['x','y']}}],'chart_scope':{'preference':preference}}
            if preference == 'required':
                summary = self.aggregate('x',operation='count',source=source)['outputs'][0]
                plan['outputs'].insert(0,summary)
            # Return a nonfinite result even without NumPy raising a warning.
            with patch('app.analysis.correlation.np.dot',return_value=float('nan')):
                response=self.send(plan,selected=source)
            self.reject(response,'Pearson correlation arithmetic failed')
            self.assertNotIn('results',response)
        with Session(self.engine) as db:
            self.assertEqual(list_saved_analyses('m2',db),[])

    def test_standalone_chart_refuses_unsafe_browser_integers_and_reopens_normal_html(self):
        import base64
        import struct
        from pathlib import Path
        from app.api.v1.analysis import generate_chart

        request={'project_id':'m2','dataset_id':'chart.json','chart_type':'bar','x':'item','y':'amount'}
        path=self.root/'chart.json'
        path.write_text('[{"item":"a","amount":9007199254740992},{"item":"b","amount":9007199254740993}]')
        with Session(self.engine) as db,self.assertRaises(HTTPException) as error:
            generate_chart(request,db)
        self.assertEqual(error.exception.status_code,400)
        self.assertIn('display safely',error.exception.detail)
        self.assertFalse(list(self.root.rglob('*.html')))

        path.write_text('[{"item":"a","amount":3.25},{"item":"b","amount":4.75}]')
        with Session(self.engine) as db:
            result=generate_chart(request,db)
        html=Path(result['chart_path']).read_text()
        # Read the trace array from the actual Plotly.newPlot call.
        call=html.rsplit('Plotly.newPlot(',1)[1]
        _, end=json.JSONDecoder().raw_decode(call.lstrip())
        traces,_=json.JSONDecoder().raw_decode(call.lstrip()[end+1:].lstrip())
        values=traces[0]['y']
        if isinstance(values,dict):
            self.assertEqual(values['dtype'],'f8')
            values=list(struct.unpack('<dd',base64.b64decode(values['bdata'])))
        self.assertEqual(values,[3.25,4.75])

    @patch('app.core.constants.CUSTOM_PYTHON_ENABLED', True)
    def test_sandbox_plotly_serializer_rejects_unsafe_generated_coordinates(self):
        from app.sandbox.runner import SandboxRunner

        (self.root/'plot.csv').write_text('x,y\n1,4\n2,8\n')
        code = 'fig = go.Figure(go.Bar(x=["a","b"], y=[9007199254740992,9007199254740993]))'
        scripts = [code, code+'\nfig.write_html("output_chart.html")',
                   'import plotly.io as pio\npio.write_html('+
                   code.removeprefix('fig = ')+', "output_chart.html")']
        for script in scripts:
            result = SandboxRunner.run_code('plot.csv',script,'m2')
            self.addCleanup(SandboxRunner.cleanup,result)
            self.assertFalse(result['success'],result)
            self.assertIn('display safely',result['error'])
        self.assertFalse(list(self.root.rglob('*.html')))

    @patch('app.core.constants.CUSTOM_PYTHON_ENABLED', True)
    def test_sandbox_preserves_nullable_sqlite_integers_until_chart_validation(self):
        import base64
        from pathlib import Path

        import numpy as np

        from app.api.v1.projects import read_chart_artifact
        from app.sandbox.runner import SandboxRunner

        database = self.root/'amounts.sqlite'
        source = 'amounts.sqlite::charges'
        rows = [('east',9007199254740992),('west',9007199254740993),('north',None)]
        query = 'SELECT label, amount, typeof(amount) FROM {} ORDER BY rowid'
        expected = [(*row,kind) for row,kind in zip(rows,('integer','integer','null'),strict=True)]
        with sqlite3.connect(database) as db:
            db.execute('CREATE TABLE charges(label TEXT, amount INTEGER)')
            db.executemany('INSERT INTO charges VALUES (?,?)',rows)
            self.assertEqual(db.execute(query.format('charges')).fetchall(),expected)

        chart = ('print(df["amount"].dtype, df["amount"].tolist())\n'
                 'fig = px.bar(df.dropna(subset=["amount"]), x="label", y="amount")')
        explicit_html = '\nfig.write_html("output_chart.html")'
        for script in (chart, chart+explicit_html):
            with self.subTest(explicit_html=script.endswith(explicit_html)):
                result = SandboxRunner.run_code(source,script,'m2')
                self.addCleanup(SandboxRunner.cleanup,result)
                self.assertIn('Int64 [9007199254740992, 9007199254740993, <NA>]',result['stdout'])
                self.assertFalse(result['success'],result)
                self.assertIn('display safely',result['error'])
                self.assertEqual(result['artifacts'],[])
                temporary = Path(result['temp_dir'])
                with sqlite3.connect(temporary/'analysis.db') as db:
                    self.assertEqual(db.execute(query.format('analysis')).fetchall(),expected)
                self.assertFalse(list(temporary.glob('*.html')))
                self.assertFalse(list(temporary.glob('figure_*.json')))
                self.assertFalse(list(self.root.rglob('*.artifact.json')))
                self.assertFalse(list(self.root.rglob('*.html')))

        with sqlite3.connect(database) as db:
            db.executemany('UPDATE charges SET amount=? WHERE label=?',[(12,'east'),(19,'west')])
        result = SandboxRunner.run_code(source,chart+explicit_html,'m2')
        self.addCleanup(SandboxRunner.cleanup,result)
        self.assertTrue(result['success'],result)
        self.assertIn('Int64 [12, 19, <NA>]',result['stdout'])
        artifact, = result['artifacts']
        self.assertEqual(artifact['status'],'ready')
        with Session(self.engine) as db:
            figure = read_chart_artifact('m2',artifact['id'],'figure',db)
            download = read_chart_artifact('m2',artifact['id'],'download',db)
        self.assertTrue(Path(download.path).is_file())
        trace, = json.loads(Path(figure.path).read_text())['data']
        self.assertEqual(trace['x'],['east','west'])
        values = trace['y']
        if isinstance(values,dict):
            values = np.frombuffer(base64.b64decode(values['bdata']),
                                   dtype=np.dtype(values['dtype']).newbyteorder('<')).tolist()
        self.assertEqual(values,[12,19])

    @patch('app.core.constants.CUSTOM_PYTHON_ENABLED', True)
    def test_sandbox_preserves_mixed_sqlite_storage_through_chart_reopening(self):
        from pathlib import Path

        from app.api.v1.projects import read_chart_artifact
        from app.sandbox.runner import SandboxRunner

        database = self.root/'workcells.sqlite'
        source = 'workcells.sqlite::mixed'
        query = 'SELECT sample, reading, typeof(reading) FROM {} ORDER BY rowid'
        rows = [('ridge',9,'integer'),('plain',10.5,'real'),('shore',None,'null')]
        with sqlite3.connect(database) as db:
            db.execute('CREATE TABLE mixed(sample TEXT, reading)')
            db.executemany('INSERT INTO mixed VALUES (?,?)',[row[:2] for row in rows])
            self.assertEqual(db.execute(query.format('mixed')).fetchall(),rows)
            expected, = db.execute('SELECT MAX(reading) FROM mixed').fetchone()
        self.assertEqual(expected,10.5)

        # Reproduce the auditor's sandbox calculation and chart, with a type trace.
        chart = ('clean = df.dropna(subset=["reading"])\n'
                 'x = float(clean["reading"].max())\nprint(x)\n'
                 'fig = go.Figure(go.Bar(x=["Maximum"], y=[x]))')
        trace_values = 'print(df["reading"].tolist())\n'
        result = SandboxRunner.run_code(source,trace_values+chart,'m2')
        self.addCleanup(SandboxRunner.cleanup,result)
        self.assertTrue(result['success'],result)
        self.assertEqual(result['stdout'].splitlines(),['[9, 10.5, None]',str(expected)])
        with sqlite3.connect(Path(result['temp_dir'])/'analysis.db') as staged:
            self.assertEqual(staged.execute(query.format('analysis')).fetchall(),rows)
        artifact, = result['artifacts']
        self.assertEqual(artifact['status'],'ready')
        with Session(self.engine) as db:
            figure = read_chart_artifact('m2',artifact['id'],'figure',db)
        trace, = json.loads(Path(figure.path).read_text())['data']
        self.assertEqual(trace['x'],['Maximum'])
        self.assertEqual(trace['y'],[expected])

        # Text that looks numeric stays text, even beside genuine numbers.
        with sqlite3.connect(database) as db:
            db.execute('INSERT INTO mixed VALUES (?,?)',('vale','20'))
            rows = db.execute(query.format('mixed')).fetchall()
        self.assertEqual(rows[-1],('vale','20','text'))
        script = ('clean = df.dropna(subset=["reading"])\n'
                  'x = pd.to_numeric(clean["reading"]).sum()\n'
                  'fig = go.Figure(go.Bar(x=["Total"], y=[x]))\n'
                  'analysis_tables = {"total": pd.DataFrame({"Total": [x]})}\n'
                  'analysis_plans = {"total": {"tool": "aggregation", "parameters": '
                  '{"measures": [{"id": "amount", "operation": "sum", "column": "reading", '
                  '"label": "Total"}]}}}')
        blocked = SandboxRunner.run_code(source,trace_values+script,'m2')
        self.addCleanup(SandboxRunner.cleanup,blocked)
        self.assertIn("[9, 10.5, None, '20']",blocked['stdout'])
        with sqlite3.connect(Path(blocked['temp_dir'])/'analysis.db') as staged:
            self.assertEqual(staged.execute(query.format('analysis')).fetchall(),rows)
        self.assertFalse(blocked['success'],blocked)
        self.assertIn('Arithmetic requires numeric values',blocked['error'])
        self.assertEqual(blocked['verified_tables'],[])
        self.assertEqual(blocked['artifacts'],[])
        self.assertEqual(len(list(self.root.rglob('*.artifact.json'))),1)

    def test_direct_xlsx_keeps_text_cells_out_of_arithmetic(self):
        from openpyxl import Workbook, load_workbook

        for name, values, cell_type in [('text.xlsx',('010','20'),'s'),('numbers.xlsx',(10,20),'n')]:
            path = self.root/name
            workbook = Workbook()
            workbook.active.append(['reading'])
            for value in values:
                workbook.active.append([value])
            workbook.save(path)
            workbook.close()
            workbook = load_workbook(path,read_only=True)
            self.assertEqual([(row[0].value,row[0].data_type) for row in
                              workbook.active.iter_rows(min_row=2)],[(value,cell_type) for value in values])
            workbook.close()
            parameters = self.aggregate('reading')['outputs'][0]['parameters']
            request = {'dataset_id':name,'plan':{'aggregation':parameters}}
            with Session(self.engine) as db:
                if cell_type == 's':
                    with self.assertRaises(HTTPException) as error:
                        execute_analysis_plan(request,db)
                    self.assertEqual(error.exception.status_code,400)
                    self.assertIn('Arithmetic requires numeric values',error.exception.detail)
                else:
                    self.assertEqual(execute_analysis_plan(request,db)['data'],[{'Value':sum(values)}])
