"""Persist a choice between typed calculations without executing either draft."""
import json

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import update

from app.models.project import DBProject
from app.services.analysis_context import latest_assistant
from app.services.request_control import checkpoint

from app.analysis.operations import ContractError, PlannerEnvelope, validate_plan, validation_issue


def pending_choice(history):
    return ((history or {}).get('unresolved_request') or {}).get('measure_choice')


def choice_payload(message_id, state, project_id=None):
    metric_request = state.get('metric_request') or {}
    return {
        'id': message_id,
        **({'project_id': project_id} if project_id else {}),
        **({'dataset_id': state['dataset_id']} if state.get('dataset_id') else {}),
        **({'database_id': metric_request['database']} if metric_request.get('database') else {}),
        **({'table_scope': metric_request['table_scope']} if metric_request.get('table_scope') else {}),
        'options': [{'id': field, 'label': state.get('labels',{}).get(field,field)} for field in state['options']],
    }


def current_choice(db, project_id):
    latest = latest_assistant(db, project_id)
    if latest:
        try:
            meta = json.loads(latest.metadata_json or '{}')
        except ValueError:
            return None, None
        state = pending_choice({'unresolved_request': meta.get('unresolved_intent')})
        if state:
            return latest, state
    return None, None


def require_current_choice(db, project_id, clarification_id):
    latest, state = current_choice(db, project_id)
    if not latest or latest.id != clarification_id:
        raise HTTPException(409, 'This clarification is no longer pending in this project.')
    return state


def fence_choice_publication(db, project_id, clarification_id):
    # Start a SQLite write transaction before re-reading the latest answer.
    # The project row stays unchanged. All assistant writes serialize against
    # this check until the caller commits the user choice and report together.
    db.execute(update(DBProject).where(DBProject.id == project_id).values(id=DBProject.id))
    checkpoint()
    require_current_choice(db, project_id, clarification_id)


def validate_clarification(value, history):
    path = '$.clarification_options'
    options = value.get('clarification_options')
    reply = value.get('clarification_reply')
    action = value.get('context_action')
    allowed = {'intent', 'context_action', 'clarification', 'clarification_options',
               'clarification_reply', 'reasoning'}
    if (value.get('intent') != 'SIMPLE' or set(value) - allowed
            or action not in ({'clarify'} if reply is not None else {'clarify', 'standalone'})):
        raise ContractError(path, 'a measure choice requires a SIMPLE clarification envelope without an executable plan')
    if (options is None) == (reply is None):
        raise ContractError(path, 'give either new options or a reply to the pending choice')
    if reply is not None:
        if history is not None and not pending_choice(history):
            raise ContractError('$.clarification_reply', 'no pending measure choice exists in this project')
    else:
        if not isinstance(options, dict) or not 2 <= len(options) <= 6:
            raise ContractError(path, 'give two to six distinct catalog measure choices')
        from app.llm.table_selector import TableSelector
        from app.analysis.joined_aggregation import column_references
        from app.services.metadata_service import MetadataService
        from app.services.planned_analysis import validate_columns

        catalog = MetadataService.request_catalog()['tables']
        resolved = {}
        for field, draft in options.items():
            option_path = path + '.' + str(field)
            try:
                plan = validate_plan({'intent': 'SIMPLE', 'analysis_plan': draft})['analysis_plan']
                output, = plan['outputs']
                if output['kind'] != 'aggregation':
                    raise ValueError('a measure choice must specify one aggregation output')
                source = output.get('source') or plan['source']
                tables = source['tables']
                TableSelector.validate_selection(
                    {'tables_needed': tables, 'join_keys': source.get('join_keys', [])}, catalog)
                if len(tables) == 1:
                    validate_columns(output['kind'], output['parameters'], source, catalog)
                matches = [(column, aliases) for table in tables for column in catalog[table]['columns']
                           if field in (aliases := column_references(table, table.split('::', 1)[-1], column))]
                if len(matches) != 1:
                    raise ValueError('use a real unambiguous catalog column as the choice')
                column, references = matches[0]
                if column in resolved:
                    raise ValueError('multiple choices name the same catalog column')
                if len(tables) == 1:
                    references = (column,)
                if not any(m['column'] in references for m in output['parameters']['measures']):
                    raise ValueError('use a real unambiguous catalog column aggregated by this option')
            except (KeyError, ValueError) as error:
                raise ContractError(option_path, str(error)) from None
            resolved[column] = plan
        value = {**value, 'clarification_options': resolved}
    try:
        return PlannerEnvelope.model_validate(value).model_dump(exclude_unset=True)
    except ValidationError as error:
        raise validation_issue(error, value, '$') from None


def resolve_clarification(envelope, history, question, dataset_id=None):
    """Return a locked plan or a text response and the state to persist."""
    previous = pending_choice(history)
    reply = envelope.get('clarification_reply')
    if previous and previous.get('kind')=='analysis_scope' and (reply is not None or envelope.get('context_action')!='standalone'):
        return None, 'Use the saved confirmation button to run the proposed calculation.', previous
    if reply is not None or (previous and envelope.get('context_action') != 'standalone'):
        reply = reply or {}
        option = reply.get('choice')
        if option in previous['options']:
            return previous['options'][option], None, None
        unavailable = reply.get('invalid_field') or option
        prefix = f'`{unavailable}` is not an available measure for this report. ' if unavailable else ''
        state = previous
    elif envelope.get('clarification_options'):
        state = {'question': question, 'options': envelope['clarification_options'], 'prompts': 0}
        if dataset_id:
            state['dataset_id'] = dataset_id
        prefix = ''
    else:
        return None, envelope.get('clarification') or 'Please clarify the calculation and source.', None

    fields = ', '.join(f'`{field}`' for field in state['options'])
    if state['prompts'] >= 2:
        prompt = f'To run this report, specify one of these measures: {fields}.'
    else:
        prompt = envelope.get('clarification') if not state['prompts'] else None
        if not prompt or not all(field in prompt for field in state['options']):
            prompt = f'Which measure should this report use? Available measures: {fields}.'
    if not state['prompts'] or state.get('disclosed_choices'):
        from app.services.publication_scope import disclosure, needs_confirmation
        choices = state.get('disclosed_choices')
        if choices is None:
            choices = [name for name,plan in state['options'].items()
                       if needs_confirmation(plan,state.get('dataset_id'))]
        scopes = [(name,disclosure(state['options'][name])) for name in choices]
        if scopes:
            if sum(len(text) for _,text in scopes)>12000:
                raise ValueError('The proposed choice scopes exceed the confirmation limit.')
            prompt += '\n\nUse a measure button to approve the scope shown for that option.\n\n' + '\n\n'.join(
                f'**{name}**\n\n{text}' for name,text in scopes)
            state = {**state,'disclosed_choices':choices}
    return None, prefix + prompt, {**state, 'prompts': min(state['prompts'] + 1, 2)}
