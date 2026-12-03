from pathlib import Path
"""Histogram evidence is derived from declared calculations, independent of wording."""
import tempfile
import unittest
from unittest.mock import patch
import pandas as pd
from app.analysis.operations import execute
from app.analysis.chart_consistency import expectation_from_result,population_summary,validate_captures
from app.core.config import settings
from app.sandbox.runner import SandboxRunner

PARAMS={'group_by':['batch'],'measures':[{'id':'mass','column':'mass_g','operation':'sum','label':'Batch mass','unit':'g'}]}

def frame():return pd.DataFrame({'batch':['a','a','b'],'mass_g':[10.,20.,30.]})
def expectation():return expectation_from_result(execute('aggregation',PARAMS,frame()),PARAMS)

class ChartPopulationTest(unittest.TestCase):
 def test_grain_filters_units_and_values_come_from_native_result(self):
  e=expectation();self.assertEqual(e['count'],2);self.assertEqual(e['total'],60)
  self.assertEqual(e['group_by'],['batch']);self.assertEqual(e['unit'],'g')
  self.assertEqual(e['fingerprint'],population_summary([30,30])['fingerprint'])
  self.assertIn('Batch mass (g)',e['caption'])
 def test_right_count_wrong_values_and_renamed_raw_rows_reject(self):
  for values in [[10,50],[10,20,30]]:
   c={'status':'ready','title':'Correct totals','observations':[population_summary(values)]}
   with self.assertRaisesRegex(ValueError,'population mismatch'):validate_captures([c],expectation())
   self.assertNotIn('population',c)
 def test_chart_identity_does_not_round_distinct_numeric_observations(self):
  for expected,actual in [(2**53-1,2**53-2),(0.01,0.010000001)]:
   self.assertNotEqual(population_summary([expected])['fingerprint'],population_summary([actual])['fingerprint'])
  with self.assertRaises(ValueError):population_summary(['0.01'])
 def test_weighted_empty_and_no_histogram_are_not_certified(self):
  for c in [{'status':'ready'},{'status':'empty'},{'status':'ready','observations':[{**population_summary([30,30]),'weighted':True}]}]:
   with self.assertRaises(ValueError):validate_captures([c],expectation())
 def test_verified_caption_is_deterministic_and_multiple_axes_match(self):
  c={'status':'ready','title':'Invented currency','observations':[population_summary([30,30])]*2}
  validate_captures([c],expectation());self.assertTrue(c['population']['verified'])
  self.assertEqual(c['title'],expectation()['caption']);self.assertNotIn('currency',c['title'])
 def test_changed_native_result_and_ambiguous_measure_reject(self):
  r=execute('aggregation',PARAMS,frame());r['data'][0]['Batch mass']=999
  with self.assertRaisesRegex(ValueError,'evidence'):expectation_from_result(r,PARAMS)
  p={**PARAMS,'measures':PARAMS['measures']+[{'id':'n','column':'mass_g','operation':'count','label':'N'}]}
  # The shared operation rejects duplicate input aggregate ownership itself.
  with self.assertRaises(ValueError):expectation_from_result(execute('aggregation',p,frame()),p)
 def test_renamed_schema_and_calendar_expression(self):
  f=frame().rename(columns={'batch':'specimen','mass_g':'energy_kwh'})
  p={'group_by':['specimen'],'measures':[{'id':'total','column':'energy_kwh','operation':'sum','label':'Energy','unit':'kWh'}]}
  e=expectation_from_result(execute('aggregation',p,f),p)
  self.assertEqual(e['fingerprint'],expectation()['fingerprint']);self.assertEqual(e['unit'],'kWh')
  p={'date_column':'observed','years':[2024],'grain':'month','metric':{'name':'Energy','aggregation':'sum','expression':{'op':'multiply','args':[{'column':'power'},{'column':'hours'}]},'unit':'kWh'}}
  r=execute('calendar_aggregate',p,pd.DataFrame({'observed':['2024-01-01'],'power':[2.],'hours':[3.]}))
  e=expectation_from_result(r,p);self.assertEqual(e['count'],12);self.assertEqual(e['total'],6);self.assertIn('power',e['formula'])

class SandboxPopulationTest(unittest.TestCase):
 @patch('app.core.constants.CUSTOM_PYTHON_ENABLED', True)
 def test_real_capture_compares_same_length_wrong_values_and_correct_values(self):
  with tempfile.TemporaryDirectory() as directory,patch.object(settings,'WORKSPACE_DIR',directory),patch.object(settings,'DATASETS_DIR',directory):
   frame().to_csv(Path(directory)/'fixture.csv',index=False)
   for code,ok in [("plt.hist([10.,50.])",False),("plt.hist(df.groupby('batch')['mass_g'].sum())",True)]:
    r=SandboxRunner.run_code('fixture.csv',code,'chart',chart_expectation=expectation())
    try:
     self.assertEqual(r['success'],ok,r.get('error'))
     if ok:self.assertTrue(r['artifacts'][0]['population']['verified'])
     else:self.assertIn('population mismatch',r['error']);self.assertEqual(r['artifacts'],[])
    finally:SandboxRunner.cleanup(r)
 @patch('app.core.constants.CUSTOM_PYTHON_ENABLED', True)
 def test_export_bound_histogram_rejects_plausible_but_wrong_values(self):
  from app.services.metadata_service import MetadataService
  code="summary=df.groupby('batch',as_index=False)['mass_g'].sum().rename(columns={'mass_g':'Batch mass'})\nanalysis_tables={'m':summary}\nanalysis_plans={'m':{'tool':'aggregation','parameters':"+repr(PARAMS)+"}}\nplt.hist([10.,50.])"
  with tempfile.TemporaryDirectory() as directory,patch.object(settings,'WORKSPACE_DIR',directory),patch.object(settings,'DATASETS_DIR',directory):
   frame().to_csv(Path(directory)/'fixture.csv',index=False)
   catalog={'tables':{'fixture.csv':{'columns':['batch','mass_g'],
                                    'documented_semantics':{'units':{'mass_g':'g'}}}}}
   with patch.object(MetadataService,'get_catalog_index',return_value=catalog):
    r=SandboxRunner.run_code('fixture.csv',code,'chart')
   try:self.assertFalse(r['success']);self.assertIn('population mismatch',r['error'])
   finally:SandboxRunner.cleanup(r)

class FinalChartSetTest(unittest.TestCase):
 @patch('app.core.constants.CUSTOM_PYTHON_ENABLED', True)
 def test_multiple_verified_exports_remain_accessible_with_declared_calculation(self):
  import json
  from app.llm.agent import Agent
  result=execute('aggregation',PARAMS,frame())
  population={**expectation(),'verified':True}
  first={'id':'a'*32,'population':population};second={'id':'b'*32,'population':population}
  def reply(code):return json.dumps({'action':'tool_call','tool':'run_code','parameters':{'code':code}})
  replies=[reply('print(1)'),reply('print(2)'),json.dumps({'action':'final_answer','content':'There are 999 observations'})]
  contract={'outputs':[{'id':'total','kind':'aggregation','source_tables':['fixture.csv'],'parameters':PARAMS}]}
  def output(artifact):return {'verified_tables':[{'id':'total','tool':'aggregation','parameters':PARAMS,'result':result}],'artifacts':[artifact]}
  with patch('app.llm.table_selector.TableSelector.select_tables',return_value={'tables_needed':['fixture.csv'],'join_keys':[]}),patch('app.sandbox.source.DatasetManager.get_dataset',return_value=True),patch('app.sandbox.source.DatasetManager.load_dataset_dataframe',return_value=frame()),patch('app.llm.agent.MetadataService.get_profile',return_value={'columns':list(frame().columns)}),patch('app.llm.agent.OllamaClient.call_model_chat',side_effect=replies),patch('app.llm.agent._execute_tool',side_effect=[('verified',output(first)),('verified',output(second))]):
   r=Agent.run('Plot the declared batch-mass distribution.','COMPLEX',{},'fixture.csv',completion_contract=contract)
  self.assertFalse(r.get('failed'),r);self.assertEqual(r['artifacts'],[first,second])
  self.assertEqual(r['results']['data'],result['data']);self.assertNotIn('999',r['content'])
  self.assertEqual(second['provenance']['step_index'],1)
  self.assertEqual(len(r['analysis_outputs']['tables']),1)
