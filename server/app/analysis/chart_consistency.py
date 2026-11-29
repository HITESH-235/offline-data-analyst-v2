"""Bind captured histogram values to a canonical operation result, never wording."""
import hashlib
import numpy as np
import pandas as pd


def population_summary(values):
    from app.analysis.checked_numeric import check_display_values, number, reduce_numeric
    raw = [number(value) for value in np.asarray(values,dtype=object).reshape(-1)]
    check_display_values(raw)
    array = np.asarray(raw,dtype=float)
    canonical = np.sort(np.where(array==0,0.,array)).astype('<f8')
    summary = {'count':len(array), 'fingerprint':hashlib.sha256(canonical.tobytes()).hexdigest(),
            'minimum':float(array.min()) if len(array) else None,
            'maximum':float(array.max()) if len(array) else None,
            'mean':float(array.mean()) if len(array) else None,
            'median':float(np.median(array)) if len(array) else None,
            'standard_deviation':float(array.std(ddof=1)) if len(array)>1 else None,
            'total':reduce_numeric(pd.Series(raw,dtype=object),'sum') if raw else 0}
    check_display_values(summary)
    return summary


def expectation_from_result(result, parameters):
    """One unambiguous numeric output; grain/filters come from its typed operation.

    No first-stage formula or entity key is guessed. A composition absent from
    the operation contract must be rejected before producing a verified chart.
    """
    from app.analysis.operations import matches,validate
    kind=result.get('analysis_kind')
    if kind not in {'aggregation','calendar_aggregate'}:
        raise ValueError('This chart population requires a supported typed aggregate or calendar result.')
    p=validate(kind,parameters)
    if not matches(kind,p,result):raise ValueError('Chart population requires unchanged native operation evidence.')
    groups=p.get('group_by',[]) if kind=='aggregation' else [result['calendar_chart']['x']]
    columns=[c for c in result['columns'] if c not in groups]
    if len(columns)!=1:raise ValueError('Chart population has ambiguous numeric output fields; no field was selected by position.')
    column=columns[0];values=[row[column] for row in result['data']]
    if not values or any(v is None or isinstance(v,bool) or not isinstance(v,(int,float)) for v in values):
        raise ValueError('Chart population is empty or has unsupported missing/nonnumeric measurements.')
    if kind=='calendar_aggregate':
        from app.analysis.calendar import expression_text
        metric=p['metric'];formula=metric['aggregation']+'('+expression_text(metric['expression'])+')' if metric.get('expression') else metric['aggregation']
        grain={'date_column':p['date_column'],'period':p['grain'],'years':p['years']}
        policy=result['verification']['empty_period_policy']+' Missing dates/nonfinite expression values are rejected.'
    else:
        provenance=result.get('measure_provenance',{}).get(column,{})
        formula=provenance or {'measures':p['measures'],'derived_measures':p.get('derived_measures',[])}
        grain={'group_by':groups,'fill_missing':p.get('fill_missing',{}),'table_limit':p.get('limit')}
        policy='The canonical aggregation defines missing inputs and groups; missing/nonfinite plotted outputs are rejected.'
    unit=result.get('units',{}).get(column)
    return {**population_summary(values),'population':'canonical result observations',
            'input_line_count':result.get('source_observation_count'), 'group_by':groups,
            'formula':formula,'grain':grain,'filters':p.get('filters',[]),
            'missing_value_policy':policy,'unit':unit,
            'caption':f"Distribution of {column}"+(f' ({unit})' if unit else '')+'; '+str(len(values))+' canonical observations.'}


def validate_captures(captures, expectation):
    if not expectation:return
    if not captures:raise ValueError('No histogram was captured for the declared result population.')
    for capture in captures:
        observations=capture.get('observations') or []
        if capture.get('status')!='ready' or not observations:
            raise ValueError('The captured chart has no verifiable histogram observations. Use a supported histogram of the declared result values.')
        for actual in observations:
            if actual.get('weighted') or actual.get('fingerprint')!=expectation['fingerprint'] or actual.get('count')!=expectation['count']:
                raise ValueError(f"Chart population mismatch: plotted {actual.get('count','unknown')} observations; expected {expectation['count']} canonical observations with identical values, grain, filters and missing-value policy. A matching count or title is insufficient.")
        capture['population']={**expectation,'verified':True}
        if expectation.get('caption'):capture['title']=expectation['caption']
