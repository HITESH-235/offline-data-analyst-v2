"""Resolve the bounded year-only continuation of a verified metric report."""
from copy import deepcopy
import re

from app.services.output_identity import OutputIdentityError


def requested_year(question):
    match = re.fullmatch(
        r'(?:change (?:that|the) year to|show the same breakdown for) ([1-9][0-9]{3})[.!?]?',
        question.strip(), re.IGNORECASE,
    )
    return int(match[1]) if match else None


def year_followup(history, year):
    candidates = {}
    for entry in history['recent_successes']:
        plan = (entry.get('analysis') or {}).get('plan')
        if not plan or not entry.get('metric_id'):
            raise OutputIdentityError('$.reference_message_id', 'Ask again with the metric and year explicitly.')
        # Identical reruns are the same candidate only when their evidence is identical.
        if not any(plan == prior['analysis']['plan']
                   and entry['metric_id'] == prior['metric_id']
                   and entry.get('dataset_context') == prior.get('dataset_context')
                   for prior in candidates.values()):
            candidates[entry['message_id']] = entry
    if len(candidates) != 1 or history.get('history_limit_reached'):
        raise OutputIdentityError('$.reference_message_id',
                                  'Identify one successful report, or ask again with the metric and year explicitly.')
    entry, = candidates.values()
    if entry['message_id'] != history.get('latest_success_id'):
        raise OutputIdentityError('$.reference_message_id', 'The last successful report is outside this scope. Ask again with the metric and year.')
    plan = deepcopy(entry['analysis']['plan'])
    if len(plan['outputs']) != 1 or plan['outputs'][0]['kind'] != 'aggregation':
        raise OutputIdentityError('$.analysis_plan.outputs', 'The saved report is outside the supported year-change scope.')
    output = plan['outputs'][0]
    filters = output['parameters'].get('filters', [])
    # Only a standalone numeric equality on a column explicitly named as a year
    # is a supported year representation. Date ranges and multiple year fields
    # require a fresh request.
    indices = [index for index, predicate in enumerate(filters)
               if re.search(r'(?:^|[._ ])year(?:$|[_ ])', predicate['column'], re.IGNORECASE)]
    if len(indices) != 1:
        raise OutputIdentityError('$.analysis_plan', 'The saved report needs one unambiguous year filter.')
    index, = indices
    predicate = filters[index]
    previous_year = predicate.get('value')
    if (predicate['operator'] != '==' or predicate.get('value_type') != 'number'
            or type(previous_year) is not int or not 1000 <= previous_year <= 9999):
        raise OutputIdentityError('$.analysis_plan', 'The saved year filter must be a numeric equality.')
    predicate['value'] = year
    return entry, {'intent': 'SIMPLE', 'context_action': 'inherit',
                   'reference_message_id': entry['message_id'], 'analysis_plan': plan,
                   'changed_fields': [f'outputs.{output["id"]}.parameters.filters.{index}.value']}
