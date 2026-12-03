"""Deterministic chat explanations from verified structured outputs only.

No interpretation model call, causal guesses, or Markdown preview tables.
The full structured output remains authoritative in Open result.
"""
import re


def number(value):
    if value is None:return 'undefined'
    if isinstance(value,float):return f'{value:,.6f}'.rstrip('0').rstrip('.')
    return f'{value:,}' if isinstance(value,int) else str(value)


def _md(value):
    """Keep data labels literal inside Markdown formatting."""
    return re.sub(r'([\\`*_{}\[\]()#+!|<>])',r'\\\1',str(value)).replace('\n',' ')


def comparison_summary(result, *, detail_link=True):
    audit=result['comparison_audit'];p=audit['parameters'];groups=p.get('group_by',[])
    label=p.get('matched_label','Matched')
    if groups:
        formula=audit['percentage_formula'];denominator=formula['denominator'];numerator=formula['numerator']
        n=sum(row[denominator] for row in result['data']);count=sum(row[numerator] for row in result['data'])
        percentage=next(c for c,u in result['units'].items() if u=='%')
        ranked=sorted((row for row in result['data'] if row[percentage] is not None),key=lambda r:r[percentage],reverse=not p.get('ascending',False))
    else:
        n=audit['comparable_count'];count=audit['matched_count'];ranked=[]
    missing=audit['missing_actual_count'];missing_comparison=audit['missing_comparison_count']
    noun=p.get('count_label','Count')
    noun='rows' if noun=='Count' else noun
    value='date' if p.get('value_type')=='date' else 'value'
    actual_name=p['column']
    comparison_name=p['value_column']
    if n:
        parts=[f'**Overall {_md(label.lower())} rate: {100*count/n:.6f}%**',
               f'**{count:,} of {n:,}** comparable {_md(noun)} matched ({_md(actual_name)} {_md(p["operator"])} {_md(comparison_name)}).']
    else:
        parts=[f'**The {_md(label.lower())} rate is undefined.**',
               f'No rows had both {value}s available for comparison.']
    if ranked:
        heading=f"{'Lowest' if p.get('ascending',False) else 'Highest'} {_md(label.lower())} rates"
        lines=[f"- **{_md(', '.join(str(row[g]) if row[g] is not None else '(missing group)' for g in groups))}:** {row[percentage]:.6f}%" for row in ranked[:3]]
        parts.append('**'+heading+'**\n\n'+'\n'.join(lines))
    notes=[]
    if audit.get('filtered_count',0):
        notes.append(f'**{missing:,}** missing {_md(actual_name)} and excluded from the rate.')
        notes.append(f'**{missing_comparison:,}** missing {_md(comparison_name)} among rows with {_md(actual_name)} and also excluded.')
    if p.get('date_part')=='date':notes.append('Rates use calendar dates; time of day is ignored.')
    if groups:
        undefined=sum(row[percentage] is None for row in result['data'])
        if undefined:notes.append(f'**{undefined:,} {"group" if undefined==1 else "groups"}** {"has" if undefined==1 else "have"} no comparable {_md(noun)}. {"Its rate remains undefined and sorts" if undefined==1 else "Their rates remain undefined and sort"} last.')
    if notes:parts.append('**Data notes**\n\n'+'\n'.join('- '+note for note in notes))
    if groups and detail_link:parts.append(f'The full breakdown for **{len(result["data"]):,} groups** is in **Open result**.')
    return '\n\n'.join(parts)


def statistics_summary(result,parameters):
    unit=parameters.get('unit')
    labels={'count':'nonmissing count','min':'minimum','max':'maximum'}
    lines=[]
    for column,values in result.get('statistics',{}).items():
        descriptions=[f"{labels.get(name,name)}: {number(value) if not isinstance(value,list) else (str(value) if not parameters.get('return_table') else str(len(value))+' values in the result table')}" for name,value in values.items()]
        lines.append('- **'+_md(column)+'**'+(' ('+_md(unit)+')' if unit else '')+': '+', '.join(descriptions)+'.')
    return '**Verified statistics**\n\n'+'\n'.join(lines)+'\n\nStatistics use nonmissing values; undefined estimates remain null.'


def table_summary(table):
    r=table['result'];kind=r.get('analysis_kind')
    if kind=='entity_rollup':
        audit=r['entity_rollup_audit']
        lines=[f"**{audit['returned_parents']:,} eligible entities** · one row per {_md(audit['entity_key'])}."]
        for child in audit['children']:
            name=_md(child['label'])
            policy='zero' if child['no_match']=='zero' else 'undefined'
            lines.append(f"- **{name}**: {child['unmatched_entities']:,} entities had no matching rows ({policy}). "
                         f"{child['missing_amount_rows']:,} matching rows had missing amounts.")
        if d:=audit.get('derived'):
            sign='+' if d['operation']=='add' else '−'
            lines.append(f"**{_md(d['label'])}** = {_md(d['left'])} {sign} {_md(d['right'])} ({_md(d['unit'])}). "
                         f"{d['undefined_entities']:,} entities have an undefined operand.")
        return '\n\n'.join(lines)
    if kind=='entity_comparison':
        audit=r['entity_audit'];p=audit['parameters'];name=p['measurement']['name']
        unit=' '+_md(p['measurement']['unit']) if p['measurement'].get('unit') else ''
        noun=_md(p.get('entity_label','Entities').lower());value='date' if p['comparison']['value_type']=='date' else 'value'
        left=_md(p['comparison']['column']);right=_md(p['comparison']['value_column'])
        lines=[f"- **{_md(g['classification'])}:** {number(g['mean'])}{unit}, from **{g['contributing_count']:,}** contributing {noun} out of **{g['comparable_count']:,}** comparable {_md(noun)}." for g in audit['groups']]
        exclusions=(f"**Exclusions:** {audit['missing_actual_count']:,} {noun} lack {left}; "
                    f"{audit['missing_comparison_count']:,} have {left} but lack {right}. "
                    f"Among comparable {noun}, {audit['missing_record_count']:,} have no measurement records and "
                    f"{audit['unusable_measurement_count']:,} have records with no usable measurement.")
        return ('**'+_md(name)+' by comparison group**\n\n'+'\n'.join(lines)+'\n\n'
                f"The selected population contains **{audit['population_count']:,} {noun}**. Measurements are averaged within each entity first; each contributing entity then has equal weight. "
                +exclusions+'\n\nThis is an association, not evidence that the comparison condition caused the difference.')
    if kind=='statistics':return statistics_summary(r,table.get('parameters',{}))
    if kind=='comparison_summary':return comparison_summary(r,detail_link=False)
    if kind=='calendar_aggregate':
        state=r['analysis_context'];metric=state['metric'];totals=r['verification']['annual_totals']
        lines=[f'- **{_md(year)}:** '+('undefined' if value is None else f'{value:,.2f}')
               for year,value in totals.items()]
        unit=f" Values are in {_md(metric['unit'])}." if metric.get('unit') else ''
        if state.get('category_column'):
            audit=r['verification']
            heading=f"**{_md(metric['name'])} by calendar {state['grain']} and {_md(state['category_column'])}**"
            if not audit['matched_row_count']:
                return heading+'\n\nNo source rows matched the selected years and filters.'
            missing=audit['missing_category_count']
            notes=[f"{audit['category_count']:,} categories across {audit['matched_row_count']:,} source rows."]
            if missing:notes.append(f"{missing:,} rows with missing categories are included as a separate group.")
            if audit['missing_measure_count']:notes.append(f"{audit['missing_measure_count']:,} rows have no usable amount.")
            return heading+'\n\nAnnual totals across all categories:\n\n'+'\n'.join(lines)+'\n\n'+' '.join(notes+[audit['empty_period_policy']])+unit
        return (f"**{_md(metric['name'])} across {len(r['data'])} calendar {state['grain']}{'s' if len(r['data'])!=1 else ''}**\n\n"
                +'Annual totals:\n\n'+'\n'.join(lines)+'\n\nEmpty periods have zero sum/count.'+unit)
    if kind=='monthly_revenue':
        f=r['verification']
        if not f['matched_row_count']:
            return f"No source observations matched **{f['year']}**. No monthly revenue was calculated."
        return (f"**Total revenue in {f['year']}: {f['total_revenue']:,.2f}**\n\n"
                f"The result covers **{r['row_count']} calendar months**, using {f['matched_row_count']:,} source observations. "
                f"Calculation: {f.get('formula','see saved mapped calculation metadata')}.")
    if kind=='correlation':
        corr=r['correlation'];pairs=[]
        for i,row in enumerate(corr['matrix']):
            for j,v in enumerate(row):
                if j>i and v is not None:pairs.append((abs(v),corr['columns'][i],corr['columns'][j],v))
        pairs.sort(reverse=True)
        text=f"**{corr['method'].title()} correlation across {len(corr['columns'])} measures**\n\nBased on {corr['source_observation_count']:,} source observations."
        if pairs:
            _,a,b,v=pairs[0];text+=f'\n\nStrongest absolute association: **{_md(a)}** and **{_md(b)}**, with a coefficient of **{v:.6f}**.'
        return text+'\n\n**Interpretation note:** Each coefficient uses the observations available for that pair. Undefined coefficients remain null. Correlation does not establish causation or statistical independence.'
    rows=r['data'];groups=table.get('parameters',{}).get('group_by',[])
    scope = r.get('result_scope', {})
    total = scope.get('full_group_count', len(rows))
    omitted = total - len(rows)
    limit_note = (f'\n\n**{omitted:,} {"group" if omitted == 1 else "groups"} omitted** by the table limit.'
                  if scope.get('limit') and omitted > 0 else '')
    if len(rows)==1:
        values=[f"{_md(c)}: {number(rows[0][c])}{' '+_md(r['units'][c]) if r.get('units',{}).get(c) else ''}" for c in r['columns']]
        text=values[0]+'.' if len(values)==1 else '**Calculated values**\n\n'+'\n'.join('- '+v for v in values)
        observations=r.get('source_observation_count')
        if type(observations) is int:
            for c, spec in r.get('measure_provenance',{}).items():
                counted=rows[0].get(c)
                if (spec.get('operation')=='count' and not spec.get('transform') and type(counted) is int
                        and 0 <= counted < observations):
                    text+=f"\n\n{_md(c)} excludes {observations-counted:,} rows with missing {_md(spec['source_column'])}."
        return text + limit_note
    text=f"**{len(rows):,} of {total:,} result rows calculated**"
    if groups:text+='\n\nGrouped by '+', '.join(_md(g) for g in groups)+'.'
    numeric=[c for c in r['columns'] if any(type(row[c]) in (int,float) for row in rows) and c not in groups]
    if groups and numeric:
        metric=r.get('result_scope',{}).get('sort_by') or numeric[0]
        if metric in numeric:
            ascending=r.get('result_scope',{}).get('sort_by')==metric and r['result_scope'].get('ascending')
            ranked=sorted((row for row in rows if row[metric] is not None),key=lambda row:row[metric],reverse=not ascending)
            if ranked:
                top=ranked[0];text+=f"\n\n{'Lowest' if ascending else 'Highest'} **{_md(metric)}**: **{_md(', '.join(str(top[g]) for g in groups))}**, at **{number(top[metric])}{' '+_md(r['units'][metric]) if r.get('units',{}).get(metric) else ''}**."
    return text + limit_note


def render(tables, question, charts=(), *, table_in_chat=False, has_detail=None):
    summaries=[]
    for table in tables:
        summary=table_summary(table)
        proof=table['result'].get('join_evidence') or {}
        excluded=[f"**{audit['unmatched']:,}** from {_md(source)}"
                  for source,audit in proof.get('sources',{}).items() if audit['unmatched']]
        if excluded:
            summary+='\n\nMatched-only join excluded '+', '.join(excluded)+' among rows eligible under source-local filters.'
        summaries.append(('**'+_md(table['label'])+'**\n\n' if len(tables)>1 else '')+summary)
    text='\n\n'.join(summaries)
    if charts and any(c.get('kind')=='result' and any(t['id']==c.get('table_id') and t['result'].get('correlation') for t in tables) for c in charts):
        text+='\n\nThe verified heatmap is available in **Open result → Chart**.'
    if has_detail is None:
        from app.services.result_presentation import disposition
        has_detail=disposition(tables,charts,table_requested=table_in_chat)['has_detail']
    if has_detail and tables and not any(t['result'].get('correlation') for t in tables) and (len(tables)>1 or any(t['parameters'].get('group_by') or len(t['result']['data'])>1 for t in tables)):
        text+='\n\nThe full breakdown is available in **Open result**.'
    if table_in_chat:
        text+='\n\n'+'\n\n'.join(markdown(t['result']) for t in tables)
    return text


def markdown(result):
    def cell(value):return _md(number(value))
    columns=result['columns']
    labels=[_md(c)+(f" ({_md(unit)})" if (unit:=result.get('units',{}).get(c)) and unit not in c else '') for c in columns]
    return '\n'.join(['| '+' | '.join(labels)+' |','|'+'---|'*len(columns),
                      *['| '+' | '.join(cell(row[c]) for c in columns)+' |' for row in result['data']]])


def incomplete_summary(status,reasons,content,*,verified=False):
    heading='What is missing' if status=='incomplete' else 'Why it stopped'
    parts=[f'**Analysis {status}**','**'+heading+'**\n\n'+'\n'.join('- '+_md(reason) for reason in reasons)]
    if content:parts.append(('**Verified findings**\n\n' if verified else '')+content)
    return '\n\n'.join(parts)
