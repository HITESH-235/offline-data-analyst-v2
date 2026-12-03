"""Offline contract replays and assembled-prompt checks, not live interpretation."""
import copy
import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import pandas as pd
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from app.analysis.operations import execute,validate_plan
from app.api.v1.analysis import execute_analysis_plan
from app.api.v1.chat import process_chat_message
from app.core.config import settings
from app.llm.agent import Agent
from app.llm.planner import QueryPlanner,CodeGenerator
from app.llm.table_selector import TableSelector,SourceClarification
from app.models.chat import ChatRequest
from app.models.project import DBProject
from app.services.analysis_context import load_context
from app.services.dataset_manager import DatasetManager
from app.services.metadata_service import MetadataService
from app.storage.sqlite.session import Base

FORBIDDEN=['northwind','olist','football','UnitPrice','ProductName','CategoryName','OrderDate','OrderID','customer_state','payment_value_cents','minutes_played']

def aggregate(source='readings.csv',unit=None):
 m={'id':'volume','column':'amount_cents','operation':'sum','label':'Amount'}
 if unit:m['unit']=unit
 return {'intent':'SIMPLE','context_action':'standalone','analysis_plan':{'source':{'tables':[source]},'outputs':[{'id':'metric','kind':'aggregation','parameters':{'group_by':['zone'],'measures':[m]}}]}}

class Offline(unittest.TestCase):
 def setUp(self):
  self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
  self.root=Path(self.temp.name)
  for field in ['WORKSPACE_DIR','DATASETS_DIR']:
   p=patch.object(settings,field,str(self.root));p.start();self.addCleanup(p.stop)
  for target in ['urllib.request.urlopen','urllib.request.OpenerDirector.open']:
   p=patch(target,side_effect=AssertionError('External calls blocked'));p.start();self.addCleanup(p.stop)
  self.catalog={'tables':{},'relationships':[]};self.profiles={}
  p=patch.object(MetadataService,'get_catalog_index',side_effect=lambda:self.catalog);p.start();self.addCleanup(p.stop)
  p=patch.object(MetadataService,'get_profile',side_effect=lambda name:self.profiles.get(name));p.start();self.addCleanup(p.stop)
 def dataset(self,name,frame,documentation=None):
  frame.to_csv(self.root/name,index=False)
  profile={'columns':list(frame.columns),'data_types':{c:str(t) for c,t in frame.dtypes.items()},'row_count':len(frame),'documented_semantics':documentation or {}}
  self.profiles[name]=profile;self.catalog['tables'][name]=profile

class AssembledPrompts(Offline):
 def assert_neutral(self,text):
  for item in FORBIDDEN:self.assertNotIn(item.lower(),text.lower(),item)
 def test_actual_planner_and_single_repair_prompts_are_catalog_bound(self):
  self.dataset('readings.csv',pd.DataFrame({'zone':['x'],'amount_cents':[7]}),{'units':{'amount_cents':'USD cents'}})
  good=aggregate(unit='USD cents');bad=copy.deepcopy(good);bad['analysis_plan']['outputs'][0]['parameters']['unknown']=True
  with patch('app.llm.client.OllamaClient.call_model',side_effect=[json.dumps(bad),json.dumps(good)]) as model:
   result=QueryPlanner.plan_query('Sum documented amounts by zone.',{**self.profiles['readings.csv'],'dataset_id':'readings.csv'})
  self.assertEqual(model.call_count,2)
  for call in model.call_args_list:
   text=call.kwargs['system_prompt']+'\n'+call.kwargs['prompt'];self.assert_neutral(text)
   self.assertIn('USD cents',text);self.assertIn('readings.csv',text)
  self.assertEqual(result['analysis_plan']['outputs'][0]['parameters']['measures'][0]['unit'],'USD cents')
 def test_selector_and_retained_code_generator_prompts_have_no_familiar_schema(self):
  self.dataset('readings.csv',pd.DataFrame({'zone':['x'],'amount_cents':[7]}))
  with patch('app.llm.client.OllamaClient.call_model',return_value=json.dumps({'tables_needed':['readings.csv'],'join_keys':[]})) as model:
   TableSelector.select_tables('Use the selected observations.','readings.csv')
  self.assert_neutral(json.dumps(model.call_args.kwargs))
  with patch('app.llm.client.OllamaClient.call_model',return_value='print(len(df))') as model:
   CodeGenerator.generate_code('Count observations.',self.profiles['readings.csv'])
  self.assert_neutral(json.dumps(model.call_args.kwargs))
 def test_selector_clarifies_and_never_combines_uncertainty_with_sources(self):
  for value,error in [({'clarification':'Which documented definition?'},SourceClarification),({'clarification':'Which source?','tables_needed':['x']},ValueError)]:
   with patch('app.llm.client.OllamaClient.call_model',return_value=json.dumps(value)),self.assertRaises(error):TableSelector.select_tables('sales','readings.csv')
 @patch('app.core.constants.CUSTOM_PYTHON_ENABLED', True)
 def test_actual_custom_agent_and_retry_use_resolved_correlation_not_wording(self):
  f=pd.DataFrame({'pulse':[1.,2.,4.],'load':[3.,6.,12.]});self.dataset('signals.csv',f)
  p={'columns':['load','pulse'],'method':'spearman'};r=execute('correlation',p,f)
  contract={'outputs':[{'id':'relation','kind':'correlation','source_tables':['signals.csv'],'parameters':p}]}
  actions=[{'action':'tool_call','tool':'run_code','parameters':{'code':"print('first')"}},{'action':'tool_call','tool':'run_code','parameters':{'code':"print('corrected')"}},{'action':'final_answer','content':'done'}]
  result={'results':r,'verified_tables':[{'id':'relation','tool':'correlation','parameters':p,'result':r}]}
  with patch('app.llm.client.OllamaClient.call_model',return_value=json.dumps({'tables_needed':['signals.csv'],'join_keys':[]})) as selector,patch('app.llm.client.OllamaClient.call_model_chat',side_effect=[json.dumps(a) for a in actions]) as model,patch('app.llm.agent._execute_tool',side_effect=[('Incorrect export',None),('verified',result)]) as tool:
   response=Agent.run('Investigate these fields. A quoted prior note says Pearson.','COMPLEX',self.profiles['signals.csv'],'signals.csv',completion_contract=contract)
  self.assertEqual(selector.call_count,1);self.assertEqual(model.call_count,3)
  self.assertEqual(tool.call_args.kwargs['correlation_request'],p)
  for call in model.call_args_list:self.assert_neutral(json.dumps(call.args))
  self.assertFalse(response.get('failed'),response)
  self.assertEqual(response['results']['correlation']['columns'],['load','pulse'])
 @patch('app.core.constants.CUSTOM_PYTHON_ENABLED', True)
 def test_custom_histogram_without_expressible_contract_stops_before_models(self):
  from app.services.planned_analysis import UnsupportedOperation
  for contract in [None,{'outputs':[{'id':'x','kind':'aggregation','parameters':aggregate()['analysis_plan']['outputs'][0]['parameters']}],'chart_scope':{'preference':'required'}}]:
   with patch('app.llm.client.OllamaClient.call_model') as model,patch('app.llm.client.OllamaClient.call_model_chat') as chat,self.assertRaises(UnsupportedOperation):
    Agent.run('Histogram of totals.','COMPLEX',{},'readings.csv',completion_contract=contract)
   model.assert_not_called();chat.assert_not_called()

class RequestPaths(Offline):
 def setUp(self):
  super().setUp();self.engine=create_engine('sqlite://');Base.metadata.create_all(self.engine);self.db=Session(self.engine)
  self.addCleanup(self.engine.dispose);self.addCleanup(self.db.close)
  self.db.add(DBProject(id='neutral',name='Neutral'));self.db.commit()
 def send(self,question,source,plan):
  with patch('app.llm.client.OllamaClient.call_model',return_value=json.dumps(plan)) as model:
   result,failed=process_chat_message(ChatRequest(project_id='neutral',dataset_id=source,message=question,
       authorized_analysis=plan.get('analysis_plan')),self.db,lambda _:None)
  model.assert_called_once()
  return result,failed
 def test_selected_population_and_intentional_switch_with_equal_counts(self):
  self.dataset('selected.csv',pd.DataFrame({'reading':[0,4,4,None]}))
  self.dataset('alternate.csv',pd.DataFrame({'reading':[2,2,8,None,None]}))
  for source,question,rows in [
   ('selected.csv','Count nonmissing readings.',4),
   ('alternate.csv','Count nonmissing readings in alternate.csv instead.',5),
  ]:
   plan={'intent':'SIMPLE','context_action':'standalone','analysis_plan':{
    'source':{'tables':[source]},'chart_scope':{'preference':'disabled'},
    'outputs':[{'kind':'aggregation','parameters':{'measures':[
     {'id':'n','column':'reading','operation':'count','label':'Readings'}]}}]}}
   with patch('app.llm.client.OllamaClient.call_model',return_value=json.dumps(plan)) as model:
    result,failed=process_chat_message(ChatRequest(project_id='neutral',dataset_id='selected.csv',message=question,
        authorized_analysis=plan['analysis_plan']),self.db,lambda _:None)
   model.assert_called_once()
   prompt=model.call_args.kwargs['prompt']
   self.assertIn('Default source: {"tables":["selected.csv"]}',prompt)
   self.assertIn('"alternate.csv":',prompt)
   self.assertTrue(prompt.endswith('Question: '+question))
   self.assertFalse(failed,result['content'])
   self.assertEqual(result['analysis_plan']['source']['tables'],[source])
   self.assertEqual(result['results']['source_observation_count'],rows)
   self.assertEqual(result['results']['data'],[{'Readings':3}])

 def test_inherit_requires_usable_success_and_preserves_baseline_source(self):
  self.dataset('samples.csv',pd.DataFrame({'reading':[0,3,4,None]}))
  self.dataset('selected.csv',pd.DataFrame({'reading':[9,9,9]}))
  plan={'intent':'SIMPLE','context_action':'standalone','analysis_plan':{
   'source':{'tables':['samples.csv']},'chart_scope':{'preference':'disabled'},
   'outputs':[{'id':'population','kind':'aggregation','parameters':{
    'filters':[{'column':'reading','operator':'>=','value':3}],
    'measures':[{'id':'n','column':'reading','operation':'count','label':'Readings'}]}}]}}
  follow=copy.deepcopy(plan)
  follow.update(context_action='inherit',reference_message_id='success_1',changed_fields=[])
  with patch('app.llm.client.OllamaClient.call_model',return_value=json.dumps(follow)) as model:
   refused,_=process_chat_message(ChatRequest(project_id='neutral',dataset_id='selected.csv',message='Same again?'),self.db,lambda _:None)
  model.assert_called_once()
  self.assertNotIn('inherit',model.call_args.kwargs['system_prompt'])
  self.assertEqual(refused['analysis_status'],'clarification')
  self.assertNotIn('results',refused)
  baseline,failed=self.send('Count readings of at least 3 in samples.csv.','samples.csv',plan)
  self.assertFalse(failed,baseline['content'])
  with patch('app.llm.client.OllamaClient.call_model',return_value=json.dumps(follow)) as model:
   result,failed=process_chat_message(ChatRequest(project_id='neutral',dataset_id='selected.csv',message='Same again?'),self.db,lambda _:None)
  model.assert_called_once()
  self.assertIn('standalone|inherit|clarify',model.call_args.kwargs['system_prompt'])
  self.assertIn('"message_id":"success_1"',model.call_args.kwargs['prompt'])
  self.assertFalse(failed,result['content'])
  resolved=result['analysis_plan']
  self.assertEqual(resolved['source']['tables'],['samples.csv'])
  self.assertEqual(resolved['outputs'][0]['id'],'population')
  self.assertEqual(resolved['outputs'][0]['parameters']['filters'],plan['analysis_plan']['outputs'][0]['parameters']['filters'])
  self.assertEqual(result['results']['data'],[{'Readings':2}])

 def test_chart_choice_is_published_and_reopened(self):
  from app.api.v1.projects import list_saved_analyses

  self.dataset('readings.csv',pd.DataFrame({'zone':['x','y','y'],'amount_cents':[7,3,5]}))
  for preference in ({'preference':'disabled'}, {'preference':'automatic'}, None):
   plan=aggregate()
   if preference is not None:
    plan['analysis_plan']['chart_scope']=preference
   question='Sum by zone.'+(' No chart.' if preference=={'preference':'disabled'} else '')
   result,failed=self.send(question,'readings.csv',plan)
   self.assertFalse(failed,result['content'])
   package=result['analysis_package']
   self.assertEqual(package['provenance']['steps'][0]['tables'],['readings.csv'])
   self.assertEqual(result['results']['data'],[{'zone':'x','Amount':7},{'zone':'y','Amount':8}])
   self.assertEqual(bool(package['charts']),preference!={'preference':'disabled'})
   self.assertEqual(package['chart_scope'].get('preference'),(preference or {}).get('preference'))
   stored=next(saved for saved in list_saved_analyses('neutral',self.db) if saved['id']==result['id'])
   self.assertEqual(stored['analysisPackage'],package)
   self.assertEqual(stored['calculation'],result['calculation'])

 def test_non_brl_unknown_currency_and_standalone_after_unrelated_success(self):
  self.dataset('pressure.csv',pd.DataFrame({'site':['a','a'],'pressure':[4.,6.]}))
  baseline={'intent':'SIMPLE','context_action':'standalone','analysis_plan':{'source':{'tables':['pressure.csv']},'outputs':[{'id':'pressure','kind':'aggregation','parameters':{'group_by':['site'],'filters':[{'column':'pressure','operator':'>','value':3}],'measures':[{'id':'p','column':'pressure','operation':'mean','label':'Pressure','unit':'kPa'}]}}]}}
  r,failed=self.send('Report mean pressure by site, in kPa.','pressure.csv',baseline);self.assertFalse(failed)
  self.dataset('readings.csv',pd.DataFrame({'zone':['x','x','y'],'amount_cents':[100,250,900]}))
  r,failed=self.send('Sum amounts in USD cents by zone.','readings.csv',aggregate(unit='USD cents'));self.assertFalse(failed)
  self.assertEqual(r['results']['units'],{'Amount':'USD cents'})
  r,failed=self.send('Do not inherit any previous units; sum the raw values by zone.','readings.csv',aggregate());self.assertFalse(failed)
  self.assertEqual(r['results']['units'],{});self.assertNotIn('BRL',r['content']);self.assertNotIn('USD',r['content'])
  with sqlite3.connect(':memory:') as db:
   pd.read_csv(self.root/'readings.csv').to_sql('observations',db,index=False)
   expected=db.execute('select zone,sum(amount_cents) from observations group by zone').fetchall()
  self.assertEqual([(v['zone'],v['Amount']) for v in r['results']['data']],expected)
  self.db.expire_all();stored=load_context(self.db,'neutral')['recent_successes'][0]['analysis']['plan']
  self.assertNotIn('unit',stored['outputs'][0]['parameters']['measures'][0])
 def test_genuinely_different_and_renamed_schemas_use_their_documented_expression(self):
  variants=[('settlements.csv',pd.DataFrame({'posted':['2024-01-01','2024-01-02','2025-02-01'],'settled':[18.,9.,13.]}),'posted',{'column':'settled'},'EUR','sum(settled)'),('line_measurements.csv',pd.DataFrame({'observed':['2024-01-01','2024-01-02','2025-02-01'],'rate':[10.,9.,13.],'units':[2,1,1],'rebate':[.1,0.,0.]}),'observed',{'op':'multiply','args':[{'column':'rate'},{'column':'units'},{'op':'subtract','args':[{'value':1},{'column':'rebate'}]}]},'GBP','sum(rate*units*(1-rebate))'),('renamed.csv',pd.DataFrame({'day':['2024-01-01','2024-01-02','2025-02-01'],'amount_cents':[1800.,900.,1300.]}),'day',{'op':'multiply','args':[{'column':'amount_cents'},{'value':.01}]},'USD','sum(amount_cents*.01)')]
  for name,f,date,expr,unit,sql in variants:
   self.dataset(name,f,{'definition':'Recognized sales','unit':unit})
   plan={'intent':'SIMPLE','context_action':'standalone','analysis_plan':{'source':{'tables':[name]},'outputs':[{'id':'metric','kind':'calendar_aggregate','parameters':{'date_column':date,'years':[2024],'grain':'month','metric':{'name':'Recognized sales','aggregation':'sum','expression':expr,'unit':unit}}}],'chart_scope':{'preference':'required'}}}
   r,failed=self.send('For 2024, report monthly recognized sales using this source definition and its original units.','settlements.csv' if name=='settlements.csv' else name,plan)
   self.assertFalse(failed,r['content']);self.assertEqual(len(r['results']['data']),12)
   with sqlite3.connect(':memory:') as db:
    f.to_sql('observations',db,index=False);expected=db.execute(f"select {sql} from observations where {date}>='2024-01-01' and {date}<'2025-01-01'").fetchone()[0]
   self.assertAlmostEqual(sum(x['Recognized sales'] for x in r['results']['data']),expected)
   self.assertAlmostEqual(expected,27);self.assertEqual(r['results']['units'],{'Recognized sales':unit})
   # Persisted baseline, explicit and implied follow-up wording share structured changes.
   for question,year in [('Repeat that for 2025.',2025),('Use the previous year instead.',2024)]:
    previous=r['id'];plan=copy.deepcopy({'intent':'SIMPLE','context_action':'inherit','reference_message_id':previous,'changed_fields':['outputs.metric.parameters.years'],'analysis_plan':r['analysis_plan']})
    plan['analysis_plan']['outputs'][0]['parameters']['years']=[year]
    self.db.expire_all();r,failed=self.send(question,name,plan);self.assertFalse(failed,r['content'])
    self.assertAlmostEqual(sum(x['Recognized sales'] for x in r['results']['data']),13 if year==2025 else 27)
 def test_ambiguous_business_definition_clarifies_without_execution(self):
  self.dataset('readings.csv',pd.DataFrame({'zone':['x'],'amount_cents':[7],'discounted':[9]}))
  plan={'intent':'SIMPLE','context_action':'clarify','clarification':'Does sales mean payments received or the documented discounted measure? Which currency/unit is intended?'}
  with patch('app.services.planned_analysis.run',side_effect=AssertionError('No calculation before clarification')):
   r,failed=self.send('What are sales?','readings.csv',plan)
  self.assertEqual(r['analysis_status'],'clarification');self.assertNotIn('results',r)
 def test_unsupported_composition_stops_without_substitute(self):
  self.dataset('readings.csv',pd.DataFrame({'zone':['x'],'amount_cents':[7]}))
  p={'intent':'SIMPLE','context_action':'standalone','unsupported_reason':'An expression aggregated to arbitrary entity keys and then plotted needs a broader observation contract; no substitute histogram was calculated.'}
  with patch('app.services.planned_analysis.run',side_effect=AssertionError('No unsupported execution')):
   r,failed=self.send('Histogram per-entity discounted totals.','readings.csv',p)
  self.assertEqual(r['analysis_status'],'unsupported');self.assertNotIn('results',r)
 def test_chat_and_direct_endpoint_reject_bare_database_even_with_orders_table(self):
  with sqlite3.connect(self.root/'neutral.db') as db:db.execute('create table Orders(id integer)');db.execute('create table Other(id integer)')
  with patch('app.llm.client.OllamaClient.call_model') as model:
   for call in [lambda:execute_analysis_plan({'dataset_id':'neutral.db','plan':{'filters':[]}},self.db),lambda:process_chat_message(ChatRequest(project_id='neutral',dataset_id='neutral.db',message='count rows'),self.db,lambda _:None)]:
    with self.assertRaises(HTTPException) as error:call()
    self.assertEqual(error.exception.status_code,400)
   model.assert_not_called()
  with self.assertRaisesRegex(ValueError,'no default'):DatasetManager.load_dataset_dataframe(type('Dataset',(),{'id':'neutral.db','table_name':None,'filepath':str(self.root/'neutral.db')})())
 def test_direct_endpoint_keeps_known_units_and_rejects_unknown_fields(self):
  self.dataset('readings.csv',pd.DataFrame({'zone':['x','x'],'amount_cents':[100,250]}))
  p=aggregate(unit='USD')['analysis_plan']['outputs'][0]['parameters'];p['measures'][0]['divide_by']=100
  r=execute_analysis_plan({'dataset_id':'readings.csv','plan':{'aggregation':p}},self.db)
  self.assertEqual(r['data'][0]['Amount'],3.5);self.assertEqual(r['units'],{'Amount':'USD'})
  with self.assertRaises(HTTPException) as error:execute_analysis_plan({'dataset_id':'readings.csv','plan':{'invented':True}},self.db)
  self.assertEqual(error.exception.status_code,400)

class MappedLegacyMonthly(unittest.TestCase):
 def test_explicit_discounted_expression_keeps_its_actual_column_names(self):
  from app.analysis.monthly_revenue import calculate_monthly_revenue,explanation
  p={'year':2024,'date_column':'recorded','unit_price_column':'tariff','quantity_column':'volume','discount_column':'reduction'}
  r=calculate_monthly_revenue(pd.DataFrame({'recorded':['2024-01-01'],'tariff':[10.],'volume':[3],'reduction':[.2]}),p)
  self.assertEqual(r['verification']['total_revenue'],24.)
  text=explanation(r)
  for column in ['tariff','volume','reduction']:self.assertIn(column,text)
  for invented in ['UnitPrice','OrderDate','OrderID','BRL']:self.assertNotIn(invented,text)

class DirectCalendar(Offline):
 def test_direct_calendar_uses_general_expression_and_selected_date_column(self):
  f=pd.DataFrame({'recorded':['2024-01-01','2024-01-02','2023-01-01'],'rate':[4.,5.,99.],'hours':[2.,3.,1.]})
  self.dataset('usage.csv',f)
  p={'date_column':'recorded','years':[2024],'grain':'month','metric':{'name':'Energy','aggregation':'sum','expression':{'op':'multiply','args':[{'column':'rate'},{'column':'hours'}]},'unit':'kWh'}}
  r=execute_analysis_plan({'dataset_id':'usage.csv','plan':{'calendar_aggregate':p}},None)
  with sqlite3.connect(':memory:') as db:
   f.to_sql('observations',db,index=False)
   expected=db.execute("select sum(rate*hours) from observations where recorded>='2024-01-01' and recorded<'2025-01-01'").fetchone()[0]
  self.assertEqual(len(r['data']),12);self.assertEqual(sum(row['Energy'] for row in r['data']),expected)
  self.assertEqual(r['units'],{'Energy':'kWh'})

class ProfilerNeutrality(Offline):
 def test_sqlite_profile_uses_explicit_table_with_extension_download_blocked(self):
  import duckdb
  path=self.root/'sources.db'
  with sqlite3.connect(path) as db:
   db.execute('create table Orders(id integer)');db.execute('insert into Orders values(999)')
   db.execute('create table Measurements(reading real)');db.executemany('insert into Measurements values(?)',[(2.,),(4.,)])
  native=duckdb.connect
  class LocalDuck:
   def __init__(self,*a,**kw):self.connection=native(*a,**kw)
   def execute(self,sql,*a,**kw):
    if sql.startswith('INSTALL'):raise RuntimeError('Extension download blocked')
    return self.connection.execute(sql,*a,**kw)
   def __getattr__(self,name):return getattr(self.connection,name)
  with patch('app.services.metadata_service.duckdb.connect',side_effect=LocalDuck):
   profile=MetadataService.generate_profile(str(path),'sources.db::Measurements')
   self.assertEqual(profile['row_count'],2);self.assertEqual(profile['columns'],['reading'])
   with self.assertRaisesRegex(ValueError,'explicit concrete table'):MetadataService.generate_profile(str(path),'sources.db')
