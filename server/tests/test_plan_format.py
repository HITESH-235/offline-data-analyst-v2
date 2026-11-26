"""Captured planner representations and negative tests at the planning boundary."""
import copy
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from app.analysis.operations import ContractError, guard_repair, validate_plan
from app.llm.planner import QueryPlanner
from app.services.metadata_service import MetadataService
from app.services.specification_context import validate_followup

FIXTURE = json.loads((Path(__file__).parent/'fixtures/plan_format_captures.json').read_text())
INVOICES = 'wharf_ledger.sqlite::invoices'
PAYMENTS = 'wharf_ledger.sqlite::payments'
EVENTS = 'event_receipts.csv'
CATALOG = {'tables': {
    INVOICES: {'columns': ['invoice_ref','region','billed_usd','issued_on']},
    PAYMENTS: {'columns': ['receipt_ref','invoice_link','collected_usd','received_on']},
    EVENTS: {'columns': ['territory','collected_usd','received_on']},
}}


class PlanFormatTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(MetadataService,'get_catalog_index',return_value=copy.deepcopy(CATALOG)))
        self.enterContext(patch('urllib.request.OpenerDirector.open',side_effect=AssertionError('No provider traffic')))
        self.history = {'recent_successes': [copy.deepcopy(FIXTURE['baseline'])]}

    def test_four_captured_drafts_are_accepted_on_the_first_call(self):
        for ident,case in FIXTURE['turns'].items():
            for index,draft in enumerate(case['drafts']):
                with self.subTest(case=ident,draft=index):
                    request=case['request']
                    source=request['dataset_id']
                    diagnostics=[]
                    with patch('app.llm.client.OllamaClient.call_model',side_effect=[json.dumps(draft)]) as model:
                        accepted=QueryPlanner.plan_query(request['message'],
                            {**CATALOG['tables'][source],'dataset_id':source},
                            analysis_context=self.history if ident=='T02' else {},diagnostics=diagnostics)
                    model.assert_called_once()
                    self.assertEqual([d['accepted'] for d in diagnostics],[True])
                    if ident=='T07':
                        choices=accepted['clarification_options']
                        self.assertEqual(set(choices),{'billed_usd','collected_usd'})
                        p=choices['billed_usd']['outputs'][0]['parameters']
                        self.assertEqual(p['group_by'],['region'])
                        self.assertEqual(p['measures'][0]['column'],'billed_usd')
                        self.assertEqual({f['column'] for f in p['filters']},{'issued_on'})
                        self.assertEqual(choices['collected_usd']['source']['tables'],[PAYMENTS,INVOICES])
                    else:
                        ref=FIXTURE['baseline']['analysis']['plan']['outputs'][0]['id']
                        self.assertEqual(accepted['analysis_plan']['outputs'][0]['id'],ref)
                        self.assertEqual(accepted['changed_fields'],[
                            f'outputs.{ref}.parameters.filters.0.value',
                            f'outputs.{ref}.parameters.filters.1.value'])

    def test_option_columns_bind_only_to_its_actual_source_and_must_be_unambiguous(self):
        for ref in ('payments.billed_usd',PAYMENTS+'.billed_usd','invoices.nonexistent'):
            draft=copy.deepcopy(FIXTURE['turns']['T07']['drafts'][0])
            choice=draft['clarification_options'][INVOICES+'.billed_usd']
            choice['outputs'][0]['parameters']['measures'][0]['column']=ref
            with self.subTest(ref=ref), self.assertRaisesRegex(ContractError,'unknown qualified column'):
                validate_plan(draft)
        ambiguous=copy.deepcopy(CATALOG)
        ambiguous['tables'][INVOICES]['columns'].append('invoices.billed_usd')
        draft=copy.deepcopy(FIXTURE['turns']['T07']['drafts'][0])
        option=draft['clarification_options'][INVOICES+'.billed_usd']
        option['outputs'][0]['parameters']['measures'][0]['column']='invoices.billed_usd'
        with patch.object(MetadataService,'get_catalog_index',return_value=ambiguous):
            with self.assertRaisesRegex(ContractError,'ambiguous qualified column'):
                validate_plan(draft)

    def test_root_ref_conflicts_unknown_ids_and_ambiguous_owners_are_rejected(self):
        draft=copy.deepcopy(FIXTURE['turns']['T02']['drafts'][0])
        unknown=copy.deepcopy(draft)
        unknown['reference_output_id']='unknown'
        with self.assertRaisesRegex(ContractError,'unknown stored output'):
            validate_plan(unknown,self.history)
        conflicting=copy.deepcopy(draft)
        conflicting['analysis_plan']['outputs'][0]['reference_output_id']='different'
        with self.assertRaisesRegex(ContractError,'conflicts'):
            validate_plan(conflicting,self.history)
        ambiguous=copy.deepcopy(draft)
        outputs=ambiguous['analysis_plan']['outputs']
        outputs.append(copy.deepcopy(outputs[0]))
        with self.assertRaisesRegex(ContractError,'ambiguous output owner'):
            validate_plan(ambiguous,self.history)

    def test_brackets_require_a_real_array_index_and_do_not_authorize_other_changes(self):
        original=FIXTURE['turns']['T02']['drafts'][0]
        stable=original['reference_output_id']
        for field in (f'outputs.{stable}.parameters.filters[99].value',
                      f'outputs.{stable}.parameters.filters[-1].value',
                      'outputs[0].parameters.filters[0].value',
                      f'outputs.{stable}.parameters.measures.0.unit[0]'):
            draft=copy.deepcopy(original)
            draft['changed_fields']=[field]
            with self.subTest(field=field),self.assertRaises(ContractError):
                validate_plan(draft,self.history)
        for change in ('source','formula','undeclared_filter'):
            draft=copy.deepcopy(original)
            ap=draft['analysis_plan']
            if change=='source':
                ap['source']['tables']=[PAYMENTS]
            elif change=='formula':
                ap['outputs'][0]['parameters']['measures'][0]['operation']='mean'
            else:
                draft['changed_fields'].pop()
            plan=validate_plan(draft,self.history)
            with self.subTest(change=change),self.assertRaisesRegex(ContractError,'undeclared field'):
                validate_followup(plan['analysis_plan'],self.history,plan['reference_message_id'],plan['changed_fields'])

    def test_repairs_share_the_same_normalization_without_loosening_meaning(self):
        original=copy.deepcopy(FIXTURE['turns']['T02']['drafts'][0])
        repaired=copy.deepcopy(FIXTURE['turns']['T02']['drafts'][1])
        repaired['changed_fields']=[p.replace('[0]','.0').replace('[1]','.1') for p in repaired['changed_fields']]
        original['analysis_plan']['outputs'][0]['parameters']['measures'][0]['column']=EVENTS+'.collected_usd'
        guard_repair(original,repaired,history=self.history)
        changed=copy.deepcopy(repaired)
        changed['analysis_plan']['outputs'][0]['parameters']['measures'][0]['operation']='mean'
        with self.assertRaisesRegex(ContractError,'changed'):
            guard_repair(original,changed,history=self.history)
        sales=copy.deepcopy(FIXTURE['turns']['T07']['drafts'][0])
        repaired_sales=copy.deepcopy(sales)
        billed=repaired_sales['clarification_options'][INVOICES+'.billed_usd']['outputs'][0]['parameters']
        billed['measures'][0]['column']='billed_usd'
        billed['group_by']=['region']
        for f in billed['filters']:
            f['column']='issued_on'
        guard_repair(sales,repaired_sales)
