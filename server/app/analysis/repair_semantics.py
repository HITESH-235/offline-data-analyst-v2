"""Compare rejected and repaired plans without executing rejected JSON.

Only explicit ownership edges are recognized. Field names and value types come
from the execution models, rather than a second list of operation parameters.
An unknown layout cannot acquire meaning just because a repair validates.
"""
import copy
import json

from pydantic import TypeAdapter, ValidationError

from app.analysis.operations import (
    AnalysisPlan, Calendar, ContractError, Metric, REGISTRY, Source,
    canonical, predicate_identity, repair_formula_identity, validate_plan,
    without_optional_nulls,
)


class ConflictingOwnership(ContractError):
    pass


def _json(value):
    # JSON identity distinguishes a boolean predicate from a numeric predicate.
    return json.dumps(value, sort_keys=True, allow_nan=False)


def _field_meaning(owner, name, value, path):
    adapter = TypeAdapter(owner.model_fields[name].annotation)
    try:
        typed = adapter.validate_python(value, strict=True)
    except ValidationError as error:
        message = error.errors(include_input=False)[0]['msg']
        raise ContractError(path, 'cannot establish field ownership: ' + message) from None
    result = without_optional_nulls(adapter.dump_python(typed, by_alias=True))
    if name in {'filters', 'eligibility_filters'}:
        result = sorted((predicate_identity(p) for p in result), key=_json)
    if owner is Calendar and name == 'years':
        result = sorted(set(result))
    return result


def _move(child, parent, owner, name, child_path, parent_path):
    meaning = _field_meaning(owner, name, child[name], child_path + '.' + name)
    if name in parent:
        existing = _field_meaning(owner, name, parent[name], parent_path + '.' + name)
        if _json(meaning) != _json(existing):
            raise ConflictingOwnership(child_path + '.' + name,
                                       'conflicting copies of ' + parent_path + '.' + name)
    else:
        parent[name] = copy.deepcopy(child[name])
    del child[name]


def _root_presentation(envelope, plan):
    for name in ('chart_scope','presentation'):
        if name in envelope:
            if envelope[name] is None:
                envelope.pop(name)
            else:
                _move(envelope,plan,AnalysisPlan,name,'$','$.analysis_plan')


def normalize_metric_draft(value):
    """Normalize only equivalent representations on the opt-in planner route."""
    result = copy.deepcopy(value)
    plan = result.get('analysis_plan') if isinstance(result, dict) else None
    if not isinstance(plan, dict) or not isinstance(plan.get('outputs'), list):
        return result
    scalar = bool(plan['outputs'])
    for index, output in enumerate(plan['outputs']):
        p = output.get('parameters') if isinstance(output, dict) and output.get('kind') == 'aggregation' else None
        if not isinstance(p, dict):
            scalar = False
            continue
        unsorted = p.get('sort_by') is None and p.get('limit') is None
        if unsorted and p.get('ascending') is None:
            p.pop('ascending', None)
        elif not unsorted and 'ascending' in p and type(p['ascending']) is not bool:
            raise ConflictingOwnership(f'$.analysis_plan.outputs[{index}].parameters.ascending',
                                      'a sorted or limited calculation needs a valid declared direction')
        measures = p.get('measures')
        scalar = (scalar and unsorted and not p.get('group_by') and not p.get('derived_measures')
                  and isinstance(measures, list) and len(measures) == 1)
    for container, path in ((result, '$'), (plan, '$.analysis_plan')):
        chart = container.get('chart_scope')
        if isinstance(chart, dict) and 'top_n' in chart:
            preference = chart.get('preference', 'automatic')
            if chart['top_n'] is None:
                inactive = preference == 'disabled' or (preference == 'automatic' and scalar)
                if chart.get('required') is True or not inactive:
                    # Omission applies the viewer default and can truncate a chart.
                    raise ConflictingOwnership(
                        path + '.chart_scope.top_n',
                        'null is ambiguous for an active chart; omission applies the default Top 10',
                    )
                chart.pop('top_n')
            elif type(chart['top_n']) is not int or chart['top_n'] not in (5, 10, 20):
                raise ConflictingOwnership(path + '.chart_scope.top_n', 'a chart ranking needs 5, 10 or 20')
    _root_presentation(result, plan)
    return result


def project_ownership(value):
    """A comparison-only projection; execution still requires strict input.

    Calendar parameters misplaced in Metric have one immediate schema owner.
    Chart scope misplaced in a single output has one analysis-wide owner.
    Multi-output chart scopes and arbitrary containers are deliberately not
    promoted: their intended ownership would be ambiguous.
    """
    result = copy.deepcopy(value)
    plan = result.get('analysis_plan') if isinstance(result, dict) else None
    if not isinstance(plan, dict) or not isinstance(plan.get('outputs'), list):
        return result
    # These presentation fields have exactly one schema owner. Relocation is a
    # representation repair; conflicting copies must still reject.
    _root_presentation(result, plan)
    for i, output in enumerate(plan['outputs']):
        if not isinstance(output, dict):
            continue
        path = f'$.analysis_plan.outputs[{i}]'
        if 'chart_scope' in output:
            if len(plan['outputs']) != 1:
                raise ContractError(path + '.chart_scope',
                                    'ambiguous analysis-wide ownership across multiple outputs')
            _move(output, plan, AnalysisPlan, 'chart_scope', path, '$.analysis_plan')
        parameters = output.get('parameters')
        model = REGISTRY.get(output.get('kind'))
        if model is Calendar and isinstance(parameters, dict):
            metric = parameters.get('metric')
            if isinstance(metric, dict):
                # Do not promote fields Metric itself owns, nor replace Metric
                # with a nested copy of itself. No search through arbitrary JSON.
                owned = model.model_fields.keys() - Metric.model_fields.keys() - {'metric'}
                for name in sorted(metric.keys() & owned):
                    _move(metric, parameters, model, name, path + '.parameters.metric',
                          path + '.parameters')
    return result


def _source(value):
    source = Source.model_validate(value).model_dump(exclude_none=True)
    # The same declared join edge may be written in either direction. Keep table
    # ordering: it can affect resolution of overlapping unqualified columns.
    source['join_keys'] = sorted(
        [sorted([(k['from_table'], k['from_column']),
                 (k['to_table'], k['to_column'])]) for k in source['join_keys']],
        key=_json,
    )
    return source


def _snapshot(value):
    value = copy.deepcopy(value)
    presentation=[{'table':(o.get('parameters',{}).get('output') or {}).get('table',True),'chart':(o.get('parameters',{}).get('output') or {}).get('chart','line')} for o in value['analysis_plan']['outputs']]
    for output in value['analysis_plan']['outputs']:
        parameters = output.get('parameters')
        if not isinstance(parameters, dict):
            continue
        metric = parameters.get('metric')
        if output.get('kind') == 'calendar_aggregate' and isinstance(metric, dict):
            if isinstance(metric.get('expression'), dict):
                metric['expression'] = repair_formula_identity(metric['expression'])
        if output.get('kind') == 'aggregation':
            for measure in parameters.get('derived_measures') or []:
                if isinstance(measure, dict) and isinstance(measure.get('expression'), dict):
                    measure['expression'] = repair_formula_identity(measure['expression'])
    # A legacy model sometimes appended prose fragments to an otherwise fully
    # typed duplicate measure list. Compare all meaningful typed constraints;
    # fragments have no executable or requested meaning and cannot own fields.
    requirements=value.get('request_requirements') or {}
    for spec in requirements.get('outputs',[]):
        if isinstance(spec,dict) and isinstance(spec.get('parameters'),dict):
            spec['measures']=[m for m in (spec.get('measures') or []) if isinstance(m,dict)]
    value = validate_plan(value)
    plan = AnalysisPlan.model_validate(value['analysis_plan']).model_dump(exclude_none=True)
    outputs = []
    for i, output in enumerate(plan['outputs']):
        source = _source(output.get('source') or plan['source'])
        parameters = output['parameters']
        if output['kind'] == 'calendar_aggregate' and parameters.get('source'):
            if _source(parameters['source']) != source:
                raise ConflictingOwnership(f'$.analysis_plan.outputs[{i}].parameters.source',
                                           'conflicting copies of the operation source')
        outputs.append({'id': output['id'], 'kind': output['kind'], 'source': source,
                        'parameters': canonical(output['kind'], parameters)})
    return {'requested_presentation':presentation,'request_requirements': value.get('request_requirements'),
            'context_action': value.get('context_action', 'standalone'),
            'reference_message_id': value.get('reference_message_id'),
            'changed_fields': sorted(set(value.get('changed_fields', []))),
            'analysis_plan': {'source': _source(plan['source']), 'outputs': outputs,
                              'chart_scope': plan['chart_scope'],'presentation':plan.get('presentation',{})}}


def _difference(before, after, path='$'):
    if isinstance(before, dict) and isinstance(after, dict):
        for key in sorted(before.keys() | after.keys()):
            child = path + '.' + key
            if key not in before or key not in after:
                return child
            difference = _difference(before[key], after[key], child)
            if difference:
                return difference
    elif isinstance(before, list) and isinstance(after, list):
        if len(before) != len(after):
            return path
        for i, (a, b) in enumerate(zip(before, after)):
            difference = _difference(a, b, f'{path}[{i}]')
            if difference:
                return difference
    elif _json(before) != _json(after):
        return path
    return None


def comparison_drafts(original, repaired, invalid_path):
    """Project only unambiguous representation repairs before identity allocation."""
    sort_path = '$.analysis_plan.outputs[0].parameters.ascending'
    source_path = '$.analysis_plan.outputs[0].source'
    if invalid_path not in {sort_path, source_path}:
        return original, repaired, False
    if not isinstance(original, dict) or not isinstance(repaired, dict):
        return original, repaired, False
    before_plan, after_plan = original.get('analysis_plan'), repaired.get('analysis_plan')
    if not isinstance(before_plan, dict) or not isinstance(after_plan, dict):
        return original, repaired, False
    before_outputs, after_outputs = before_plan.get('outputs'), after_plan.get('outputs')
    if not isinstance(before_outputs, list) or not isinstance(after_outputs, list):
        return original, repaired, False
    if len(before_outputs) != 1 or len(after_outputs) != 1:
        return original, repaired, False
    before, after = before_outputs[0], after_outputs[0]
    if not isinstance(before, dict) or not isinstance(after, dict):
        return original, repaired, False
    if invalid_path == sort_path:
        params = before.get('parameters')
        if (before.get('kind') != 'aggregation' or not isinstance(params, dict)
            or 'ascending' not in params or params['ascending'] is not None):
            return original, repaired, False
        if params.get('sort_by') is not None or params.get('limit') is not None:
            raise ContractError(invalid_path, 'cannot infer a requested ranking direction; clarify instead')
    else:
        source = before_plan.get('source')
        override = before.get('source')
        if (not isinstance(override, str) or not isinstance(source, dict)
            or source.get('tables') != [override] or source.get('join_keys')):
            return original, repaired, False

    original, repaired = copy.deepcopy(original), copy.deepcopy(repaired)
    before = original['analysis_plan']['outputs'][0]
    after = repaired['analysis_plan']['outputs'][0]
    if invalid_path == sort_path:
        before['parameters'].pop('ascending')
    else:
        before.pop('source')  # The exact same effective source is already declared.
    if (original.get('context_action', 'standalone') == repaired.get('context_action', 'standalone') == 'standalone'
        and before.get('id') is None and after.get('id') is None):
        before['id'] = after['id'] = 'repair_comparison_output'
    return original, repaired, True


def compare_typed_repair(original, repaired):
    projected = project_ownership(original)
    plan = projected.get('analysis_plan') if isinstance(projected, dict) else None
    outputs = plan.get('outputs') if isinstance(plan, dict) else None
    if isinstance(outputs, list):
        for index, output in enumerate(outputs):
            if not isinstance(output, dict):
                raise ContractError(
                    f'$.analysis_plan.outputs[{index}]',
                    'cannot verify a repair of a non-object output; clarify instead',
                )
    try:
        before = _snapshot(projected)
    except ConflictingOwnership:
        raise
    except (ValueError, TypeError, KeyError):
        # Other malformed fields still use the conservative semantic-atom guard.
        # Ownership conflicts above are never swallowed by this fallback.
        return projected, False
    after = _snapshot(repaired)
    difference = _difference(before, after)
    if difference:
        detail = ('population predicates' if any(name in difference for name in ('.filters', '.eligibility_filters'))
                  else 'a requested calculation field or scope')
        raise ContractError(difference,
                            'schema repair changed ' + detail + '; clarify instead')
    return projected, True
