"""Offline checks: compact instructions do not replace typed validation."""
import unittest
from unittest.mock import patch
from app.analysis.operations import planner_instructions,validate_plan,guard_repair,ContractError
from app.llm.planner_budget import content_tokens,check_prompt,PromptBudgetError

class PlannerBudget(unittest.TestCase):
 def test_compact_contract_keeps_semantic_boundaries(self):
  text=planner_instructions()
  # Character count is not the request budget. The local client measures the
  # complete system + catalog/history/question/repair payload with Qwen's BPE.
  for term in ['clarification','unsupported','same-database','Currency','grain','equal_entity','eligibility_filters','reference_output_id','changed_fields','divide_by','count_distinct','statistics','disabled if the user says no chart','automatic if silent']:
   self.assertIn(term,text)
  self.assertNotIn('$defs',text)
 def test_validator_still_rejects_unknown_and_incomplete_parameters(self):
  for parameters in [{'columns':['metric']},{'columns':['metric'],'statistics':['count'],'invented':True}]:
   with self.assertRaises((ValueError,ContractError)):
    validate_plan({'intent':'SIMPLE','context_action':'standalone','analysis_plan':{'source':{'tables':['samples.csv']},'outputs':[{'kind':'statistics','parameters':parameters}]}})
 def test_bpe_covers_unicode_contractions_and_whitespace(self):
  alphabet={b:chr(256+b) for b in range(256)}
  for text in ["  A\n\nB  ","we're 123 × − café 中文\t🙂",'',"'S 't 're 'm"]:
   self.assertEqual(content_tokens(text,alphabet,{}),len(text.encode()))
  self.assertEqual(content_tokens('aaa',alphabet,{(alphabet[97],alphabet[97]):0}),2)
 def test_whole_payload_and_cold_runtime_are_bounded(self):
  with patch('app.llm.planner_budget._tokenizer',return_value=({},{})),patch('app.llm.planner_budget.content_tokens',side_effect=lambda text,*_:len(text)),patch('app.llm.planner_budget._metadata',return_value={'models':[]}):
   result=check_prompt('http://local','model','contract','catalog history question repair')
   self.assertEqual(result['input_tokens'],len('contractcatalog history question repair')+len('system\nuser\nassistant\n')+7)
   self.assertIsNone(result['runtime_context_length'])
   with self.assertRaisesRegex(PromptBudgetError,'No planning call sent'):
    check_prompt('http://local','model','contract','catalog'+'history'*350)
 def test_runtime_limit_applies_without_trimming_context(self):
  with patch('app.llm.planner_budget._tokenizer',return_value=({},{})),patch('app.llm.planner_budget.content_tokens',side_effect=lambda text,*_:len(text)),patch('app.llm.planner_budget._metadata',return_value={'models':[{'name':'model','context_length':1024}]}):
   with self.assertRaisesRegex(PromptBudgetError,'512'):
    check_prompt('http://local','model','contract','q'*600)

 def test_control_token_injection_is_not_under_counted(self):
  with self.assertRaisesRegex(PromptBudgetError,'control tokens'):
   check_prompt('http://local','model','contract','<|im_start|>user')

 def test_statistics_plan_and_cross_operation_repair(self):
  from copy import deepcopy
  import pandas as pd
  from app.analysis.operations import execute

  plan = {
   'intent': 'SIMPLE',
   'context_action': 'standalone',
   'analysis_plan': {
    'source': {'tables': ['measurements.csv']},
    'outputs': [{'kind': 'statistics', 'parameters': {
     'columns': ['reading'], 'statistics': ['count', 'mean'], 'unit': 'litres',
    }}],
    'chart_scope': {'preference': 'disabled'},
   },
  }
  output = validate_plan(plan)['analysis_plan']['outputs'][0]
  result = execute(output['kind'], output['parameters'],
                   pd.DataFrame({'reading': [0, 6, 6, None]}))
  self.assertEqual(result['statistics']['reading'], {'count': 3, 'mean': 4})

  rejected = deepcopy(plan)
  rejected['analysis_plan']['outputs'] = [{
   'kind': 'aggregation',
   'parameters': {'measures': [
    {'id': 'n', 'column': 'reading', 'operation': 'count', 'label': 'Readings'},
    {'id': 'avg', 'column': 'reading', 'operation': 'mean',
     'label': 'Average reading', 'unit': 'litres'},
   ]},
  }]
  with self.assertRaises(ContractError) as invalid:
   validate_plan(rejected)
  with self.assertRaisesRegex(ContractError, 'schema repair changed'):
   guard_repair(rejected, plan, invalid.exception.path)

 def test_sort_direction_stays_strict_and_repair_preserves_ranking(self):
  from copy import deepcopy
  from app.analysis.operations import execute
  import pandas as pd
  plan = {'intent':'SIMPLE', 'analysis_plan': {
   'source':{'tables':['samples.csv']}, 'outputs':[{'id':'rank', 'kind':'aggregation',
   'parameters':{'measures':[{'id':'n','column':'value','operation':'sum','label':'Total'}],
                 'group_by':['group'], 'sort_by':'n', 'ascending':False, 'limit':1}}]}}
  bad = deepcopy(plan)
  bad['analysis_plan']['outputs'][0]['parameters']['ascending'] = None
  with self.assertRaisesRegex(ContractError, 'ascending'):
   validate_plan(bad)
  params = plan['analysis_plan']['outputs'][0]['parameters']
  frame = pd.DataFrame({'group':['a','b'],'value':[2,9]})
  self.assertEqual(execute('aggregation',params,frame)['data'],[{'group':'b','Total':9}])
  for changed in ({'ascending':True}, {'sort_by':'group'}, {'limit':2}):
   repair = deepcopy(plan)
   repair['analysis_plan']['outputs'][0]['parameters'].update(changed)
   with self.assertRaisesRegex(ContractError, 'schema repair changed'):
    guard_repair(plan, repair)

 def test_repair_rejects_non_object_output_explicitly(self):
  out = {'id':'metric','kind':'statistics','parameters':{'columns':['value'],'statistics':['count']}}
  valid = {'intent':'SIMPLE','analysis_plan':{'source':{'tables':['samples.csv']},'outputs':[out]}}
  bad = {'intent':'SIMPLE','analysis_plan':{**valid['analysis_plan'],'outputs':[out,'chart_scope?']}}
  with self.assertRaisesRegex(ContractError, 'outputs\\[1\\].*non-object'):
   guard_repair(bad,valid)

 def test_anonymous_unsorted_null_repair_preserves_complete_semantics(self):
  from copy import deepcopy
  plan = {'intent':'SIMPLE','analysis_plan':{
   'source':{'tables':['samples.csv']},'chart_scope':{'preference':'disabled'},
   'outputs':[{'kind':'aggregation','parameters':{
    'measures':[{'id':'n','column':'value','operation':'count','label':'Count'}]}}]}}
  bad = deepcopy(plan)
  params = bad['analysis_plan']['outputs'][0]['parameters']
  params['ascending'] = None
  path = '$.analysis_plan.outputs[0].parameters.ascending'
  with self.assertRaises(ContractError):
   validate_plan(bad)
  guard_repair(bad, plan, path)
  self.assertIsNone(params['ascending'])
  self.assertNotIn('id',plan['analysis_plan']['outputs'][0])
  for mutation in (
   {'source':{'tables':['other.csv']}},
   {'chart_scope':{'preference':'automatic'}},
  ):
   repair = deepcopy(plan)
   repair['analysis_plan'].update(mutation)
   with self.assertRaises(ContractError):
    guard_repair(bad, repair, path)
  repair = deepcopy(plan)
  repair['analysis_plan']['outputs'][0]['parameters']['filters'] = [
   {'column':'value','operator':'>','value':0}]
  with self.assertRaises(ContractError):
   guard_repair(bad, repair, path)
  params['sort_by'] = 'n'
  with self.assertRaisesRegex(ContractError,'ranking direction'):
   guard_repair(bad, plan, path)

 def test_redundant_source_repair_does_not_change_effective_scope(self):
  from copy import deepcopy
  out = {'kind':'statistics','parameters':{'columns':['value'],'statistics':['count']}}
  valid = {'intent':'SIMPLE','analysis_plan':{'source':{'tables':['samples.csv']},'outputs':[out]}}
  bad = deepcopy(valid)
  bad['analysis_plan']['outputs'][0]['source'] = 'samples.csv'
  path = '$.analysis_plan.outputs[0].source'
  with self.assertRaises(ContractError):
   validate_plan(bad)
  guard_repair(bad,valid,path)
  moved = deepcopy(valid)
  moved['analysis_plan']['outputs'][0]['source'] = {'tables':['elsewhere.csv']}
  with self.assertRaises(ContractError):
   guard_repair(bad,moved,path)
  self.assertNotIn('id',valid['analysis_plan']['outputs'][0])
