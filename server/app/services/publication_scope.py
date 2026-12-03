"""Authorize material plan choices using typed client input or a stored confirmation."""
import json

from app.analysis.operations import ContractError, validate_plan
from app.analysis.source_units import needs_unit_confirmation
from app.services.metadata_service import MetadataService
from app.services.specification_context import _state


LIMITED_REPORT_OPTION = "run_limited_report"


def verify_client_plan(plan, supplied, *, history=None, reference=None):
    request = {'intent':'SIMPLE','analysis_plan':supplied}
    if reference is not None:
        request.update(context_action='inherit',reference_message_id=reference)
    approved = validate_plan(request,history=history)['analysis_plan']
    # JSON comparison also distinguishes real and integer literals.
    actual,expected = _state(plan),_state(approved)
    for state in (actual,expected):
        state['outputs'] = list(state['outputs'].values())
    if _identity(actual) != _identity(expected):
        raise ContractError('$.analysis_plan', 'The plan differs from the user-authorized analysis specification.')


def _identity(value):
    return json.dumps(value,sort_keys=True,ensure_ascii=False,allow_nan=False)


def needs_confirmation(plan, selected, baseline=None):
    if baseline is not None:
        fresh, prior = _state(plan), _state(baseline)
        for state in (fresh,prior):
            state.pop('chart_scope')
            state.pop('presentation')
        if _identity(fresh) != _identity(prior):
            return True
    catalog = MetadataService.request_catalog().get('tables',{})
    for output in plan['outputs']:
        source = output.get('source') or plan['source']
        parameters = output['parameters']
        if needs_unit_confirmation(output['kind'],parameters,source,catalog):
            return True
        if baseline is None and ((selected is not None and source['tables']!=[selected]) or
                (source.get('population') or {}).get('mode')=='matched_only' or
                any(parameters.get(field) is not None and parameters.get(field)!=[]
                    for field in ('filters','eligibility_filters','years','year','limit') if field in parameters) or
                parameters.get('fill_missing') or parameters.get('derived_measures') or
                any(child.get('filters') for child in parameters.get('children',[]))):
            return True
    return False


def disclosure(plan):
    # Show the complete typed choices without trusting the planner's paraphrase.
    text = json.dumps(_state(plan),ensure_ascii=False,allow_nan=False,indent=2)
    if len(text)>12000:
        raise ValueError('The proposed scope exceeds the confirmation limit. Split this request into smaller analyses.')
    return '~~~json\n'+text.replace('~',r'\u007e')+'\n~~~'


def grouped_limits(plan):
    return [(output['id'], output['parameters']) for output in plan['outputs']
            if output['kind'] == 'aggregation' and output['parameters'].get('group_by')
            and output['parameters'].get('limit') is not None]


def proposal(plan, question, selected):
    rankings = grouped_limits(plan)
    option, label = 'run_report', 'Confirm and run report'
    message = 'Please confirm the proposed source and calculation scope before I run it.'
    if rankings:
        from app.services.answer_summary import _md

        option, label = LIMITED_REPORT_OPTION, 'Approve table limit and run'
        lines = []
        for output_id, p in rankings:
            sort = next((m['label'] for m in p['measures'] if m['id'] == p['sort_by']), p['sort_by'])
            order = 'ascending' if p.get('ascending', True) else 'descending'
            lines.append(f"- {_md(output_id)}: Keep at most **{p['limit']:,} groups**, "
                         f"sorted by {_md(sort)} ({order}). Groups beyond the limit will be omitted from the saved table.")
        message = ('This plan would return a **limited table**. Approve the limit and ranking below, '
                   'or ask for a full breakdown to keep every group.\n\n' + '\n'.join(lines))
    state = {'kind':'analysis_scope','question':question,'dataset_id':selected,'prompts':1,
             'options':{option:plan},'labels':{option:label}}
    return message + '\n\n' + disclosure(plan), state


def require_custom_scope(contract, selected):
    for output in contract.get('outputs',[]):
        source = {'tables':output.get('source_tables') or [selected]}
        if source['tables']!=[selected] or output.get('filters') or output.get('scope',{}).get('mode')=='top':
            raise ValueError('Custom calculation scope needs a supported typed analysis for confirmation.')
        if 'parameters' in output and needs_confirmation(
                {'source':source,'outputs':[{'kind':output['kind'],'parameters':output['parameters']}]},selected):
            raise ValueError('Custom calculation scope needs a supported typed analysis for confirmation.')
