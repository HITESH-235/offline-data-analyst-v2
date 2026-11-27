import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app.llm.planner import QueryPlanner
from app.llm.planner_budget import check_prompt, PromptBudgetError
from app.services.category_context import observed_category_context, PROMPT_CATEGORY_BYTES
from app.services.metadata_service import MetadataService
from test_plan_format import CATALOG


def domains(text):
    return json.loads(text.strip().split('mapping: ',1)[-1])


class CategoryContextTest(unittest.TestCase):
    def test_real_profile_cache_keeps_text_boolean_and_integer_types(self):
        with tempfile.TemporaryDirectory() as folder:
            table=Path(folder)/'depots.csv'
            table.write_text('phase,dispatch,grade,facility_id,comment,email\n'
                             'open,true,2,D1,internal note,user@example.test\n'
                             'closed,false,7,D2,internal note,user@example.test\n'
                             'open,true,2,D3,internal note,user@example.test\n'
                             'closed,false,7,D4,internal note,user@example.test\n'
                             'open,true,2,D5,internal note,user@example.test\n')
            profile=MetadataService.generate_profile(str(table),table.name)
            cached=json.loads(json.dumps(profile))
        evidence=domains(observed_category_context(cached,{}))
        self.assertEqual(set(evidence),{'phase','dispatch','grade'})
        self.assertEqual(evidence['phase'],{'coverage':'complete','values':['open','closed']})
        self.assertEqual(evidence['dispatch']['values'],[True,False])
        self.assertIs(type(evidence['dispatch']['values'][0]),bool)
        self.assertEqual(evidence['grade']['values'],[2,7])
        self.assertIs(type(evidence['grade']['values'][0]),int)
        self.assertEqual(cached['categorical_summary']['grade']['top_frequent_values'][0]['value'],'2')

    def test_prompt_uses_selected_profile_without_rows_or_sensitive_domains(self):
        columns=['phase','opaque','flag','contact_info','ref','segment','notes','location','freeform','label']
        vals={k:['shown','hidden'] for k in columns}
        vals.update(phase=['ready','paused','retired','manual','limited','standby','training','planned'],
                    opaque=['K','Z'],flag=[True,False],contact_info=['Avery'],
                    location=['14 North Oak Road'],freeform=['This is a much longer piece of free form prose'])
        profile={'dataset_id':'data.sqlite::depots','columns':columns,'data_types':{c:'VARCHAR' for c in columns},
                 'categorical_summary':{c:{'is_identifier_like':False,'observed_values':v} for c,v in vals.items()}}
        profile['data_types']['flag']='BOOLEAN'
        profile['categorical_summary']['label']['is_identifier_like']=True
        source=profile['dataset_id']
        catalog={'tables':{source:{'columns':columns,'documented_semantics':{'sensitive_columns':['contact_info']}},
                           'unrelated.csv':{'columns':['phase'],'categorical_summary':{'phase':{'observed_values':['UNRELATED']}}}},
                 'relationships':[{'from_table':source,'to_table':'data.sqlite::x','column_pairs':[
                    {'from_column':'ref','to_column':'ref'},{'from_column':'segment','to_column':'zone'}]}]}
        supplied={'intent':'SIMPLE','context_action':'clarify','clarification':'Which value represents active?'}
        with patch.object(MetadataService,'get_catalog_index',return_value=catalog), \
             patch('app.llm.client.OllamaClient.call_model',return_value=json.dumps(supplied)) as model:
            QueryPlanner.plan_query('Report where departments are ready.',profile)
        model.assert_called_once()
        prompt=model.call_args.kwargs['prompt']
        evidence=model.call_args.kwargs['optional_context']
        self.assertIn(evidence,prompt)
        self.assertLessEqual(len(evidence.encode()),PROMPT_CATEGORY_BYTES)
        self.assertEqual(set(domains(evidence)),{'phase','opaque','flag'})
        self.assertEqual(domains(evidence)['phase'],{'coverage':'sample','values':vals['phase'][:6]})
        for excluded in ('UNRELATED','Avery','North Oak','longer piece','"notes":{','"ref":{','"segment":{'):
            self.assertNotIn(excluded,evidence)
        self.assertIn('Clarify opaque codes',evidence)

    def test_legacy_text_values_and_high_cardinality_cutoff(self):
        profile={'dataset_id':'example.csv','columns':['phase','number','channel'],
                 'data_types':{'phase':'VARCHAR','number':'INTEGER','channel':'VARCHAR'},
                 'categorical_summary':{name:{'is_identifier_like':False,
                    'top_frequent_values':[{'value':v,'frequency':9} for v in values]}
                 for name,values in [('phase',['ready','queued']),('number',['0','1']),
                                     ('channel',[f'band{i}' for i in range(15)])]}}
        self.assertEqual(domains(observed_category_context(profile,{})),
                         {'phase':{'coverage':'complete','values':['ready','queued']}})

    def test_optional_category_block_cannot_push_local_input_past_budget(self):
        optional='evidence\n'
        request='N'*460
        with patch('app.llm.planner_budget._tokenizer',return_value=({},{})), \
             patch('app.llm.planner_budget.content_tokens',side_effect=lambda text,*_:len(text)), \
             patch('app.llm.planner_budget._metadata',return_value={'models':[{'name':'model','context_length':996}]}):
            result=check_prompt('http://local','model','rule',request+optional,optional_context=optional)
            bare=check_prompt('http://local','model','rule',request)
            self.assertTrue(result['optional_context_omitted'])
            self.assertEqual(result['input_tokens'],bare['input_tokens'])
            with self.assertRaises(PromptBudgetError):
                check_prompt('http://local','model','rule',request+'N'*30+optional,optional_context=optional)

    def test_captured_root_presentation_rejects_then_repairs(self):
        fixture=Path(__file__).parent/'fixtures/category_clarification_presentation.json'
        drafts=json.loads(fixture.read_text())
        with patch.object(MetadataService,'get_catalog_index',return_value=CATALOG), \
             patch('app.llm.client.OllamaClient.call_model',side_effect=[json.dumps(x) for x in drafts]) as model:
            diagnostics=[]
            plan=QueryPlanner.plan_query('Resolve the requested measure choice.',{},diagnostics=diagnostics)
        self.assertEqual(model.call_count,2)
        self.assertEqual([d['accepted'] for d in diagnostics],[False,True])
        self.assertIn('clarification envelope',diagnostics[0]['error'])
        self.assertEqual(set(plan['clarification_options']),{'billed_usd','collected_usd'})
