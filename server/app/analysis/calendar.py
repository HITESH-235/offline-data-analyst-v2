"""Validated calendar aggregation of a structured metric, independent of model prose."""
import numpy as np
import pandas as pd
from app.analysis.filtering import parse_dates,filter_data


PERIOD_LABELS = {'month': 'Month', 'quarter': 'Quarter', 'year': 'Year'}
PERIOD_COUNTS = {'month': 12, 'quarter': 4, 'year': 1}
MAX_GROUPED_ROWS = 30000


def evaluate(node,df,depth=0,*,allow_missing=False):
    if not isinstance(node,dict) or depth>6:raise ValueError('Invalid metric expression.')
    if set(node)=={'column'}:
        name=node['column']
        if name not in df:raise ValueError(f'Unknown metric column {name!r}.')
        values=pd.to_numeric(df[name],errors='raise')
    elif set(node)=={'value'} and isinstance(node['value'],(int,float)) and not isinstance(node['value'],bool):values=node['value']
    elif (set(node)=={'op','args'} and node['op'] in {'multiply','subtract','add'}
          and isinstance(node['args'],list) and 2<=len(node['args'])<=8
          and (node['op']!='subtract' or len(node['args'])==2)):
        values=evaluate(node['args'][0],df,depth+1,allow_missing=allow_missing)
        for arg in node['args'][1:]:
            right=evaluate(arg,df,depth+1,allow_missing=allow_missing)
            values=values*right if node['op']=='multiply' else values-right if node['op']=='subtract' else values+right
    else:raise ValueError('Unsupported metric expression; use column/value leaves and multiply/subtract/add operators.')
    numeric=np.asarray(values,dtype=float)
    invalid=np.isinf(numeric) if allow_missing else ~np.isfinite(numeric)
    if invalid.any():raise ValueError('Metric contains non-finite values.' if allow_missing else 'Metric contains missing or non-finite values.')
    return values


def calculate(df,state):
    from app.analysis.operations import validate
    state=validate("calendar_aggregate",state,"$.calendar")
    grain=state.get('grain');years=state.get('years');metric=state.get('metric',{})
    if grain not in {'month','quarter','year'}:raise ValueError('Grouping must be month, quarter, or year.')
    if not isinstance(years,list) or not years or len(years)>10 or any(type(y)!=int or not 1678<=y<=2260 for y in years):raise ValueError('Provide one to ten valid calendar years.')
    years=sorted(set(years));state['years']=years
    if not isinstance(metric.get('name'),str) or not metric['name'] or metric.get('aggregation') not in {'sum','count'}:raise ValueError('Metric requires a name and sum/count aggregation.')
    date=state.get('date_column')
    if date not in df:raise ValueError(f'Unknown date column {date!r}.')
    base=filter_data(df,state['filters']) if state.get('filters') else df.copy()
    dates=parse_dates(base[date],date)
    if dates.isna().any():raise ValueError('Calendar analysis cannot discard missing dates.')
    base=base.reset_index(drop=True);dates=dates.reset_index(drop=True)
    in_scope=dates.dt.year.isin(years)
    base=base.loc[in_scope].reset_index(drop=True)
    dates=dates.loc[in_scope].reset_index(drop=True)
    category=state.get('category_column')
    values=evaluate(metric.get('expression'),base,allow_missing=category is not None) if metric['aggregation']=='sum' else pd.Series(1.,index=base.index)
    if np.isscalar(values):values=pd.Series(values,index=base.index)
    observations=pd.DataFrame({'Year':dates.dt.year,'Period':dates.dt.month if grain=='month' else dates.dt.quarter if grain=='quarter' else 1,'Value':values})
    if category is not None:
        if category not in base:raise ValueError(f'Unknown category column {category!r}.')
        return calculate_grouped(observations,base[category],state)
    grouped=observations.groupby(['Year','Period']).Value.sum()
    totals={str(year):float(observations.loc[observations.Year==year,'Value'].sum()) for year in years}
    compare=state.get('compare',False)
    if type(compare)!=bool:raise ValueError('compare must be boolean.')
    name=metric['name'];label=PERIOD_LABELS[grain]
    count=PERIOD_COUNTS[grain]
    data=[]
    if compare:
        for period in range(1,count+1):
            row={label:f'Q{period}' if grain=='quarter' else f'{period:02d}' if grain=='month' else 'Annual'}
            row.update({f'{name} {year}':float(grouped.get((year,period),0.)) for year in years});data.append(row)
        measures=[f'{name} {year}' for year in years]
    else:
        for year in years:
            for period in range(1,count+1):
                key=period_key(year,period,grain)
                data.append({label:key,name:float(grouped.get((year,period),0.))})
        measures=[name]
    return {'analysis_kind':'calendar_aggregate','columns':[label,*measures],'data':data,'row_count':len(data),
            'analysis_context':state,'source_observation_count':len(observations),
            'units':{m:metric['unit'] for m in measures} if metric.get('unit') else {},
            'verification':{'annual_totals':totals,'matched_row_count':len(observations),'empty_period_policy':'Empty calendar periods are included with zero sum/count.'},
            'calendar_chart':{'x':label,'series':measures,'grain':grain},
            'data_types':{label:'category',**{m:'float' for m in measures}}}


def period_key(year,period,grain):
    return f'{year}-Q{period}' if grain=='quarter' else f'{year}-{period:02d}' if grain=='month' else str(year)


def category_key(value):
    if pd.api.types.is_scalar(value) and pd.isna(value):return ('missing',None)
    if isinstance(value,np.generic):value=value.item()
    if type(value) not in (str,bool,int,float) or type(value) is float and not np.isfinite(value):
        raise ValueError('Calendar categories must be finite numbers, booleans, text, or missing.')
    kind='number' if type(value) in (int,float) else type(value).__name__
    return (kind,value)


def calculate_grouped(observations,categories,state):
    """One row per selected period and observed category, including null categories."""
    from app.services.request_control import checkpoint

    metric=state['metric'];name=metric['name'];grain=state['grain'];years=state['years']
    category=state['category_column'];label=PERIOD_LABELS[grain]
    counting=metric['aggregation']=='count'
    keys=categories.map(category_key)
    groups=sorted(set(keys),key=lambda key:(key[0]=='missing',key[0],key[1]))
    group_ids={key:index for index,key in enumerate(groups)}
    period_count=PERIOD_COUNTS[grain]
    if len(groups)*len(years)*period_count>MAX_GROUPED_ROWS:
        raise ValueError(f'Grouped calendar table exceeds {MAX_GROUPED_ROWS:,} period/category rows. Narrow the years or filter the categories.')
    observations['Group']=keys.map(group_ids)
    sums=observations.groupby(['Year','Period','Group']).Value.sum(min_count=1)
    annual=observations.groupby('Year').Value.sum(min_count=1)
    empty=0 if counting else None

    def number(value):
        if pd.isna(value):return None
        if not np.isfinite(value):raise ValueError('Calendar totals contain non-finite values.')
        return int(value) if counting else float(value)

    data=[]
    for year in years:
        for period in range(1,period_count+1):
            checkpoint()
            key=period_key(year,period,grain)
            data.extend({label:key,category:group[1],name:number(sums.get((year,period,i),empty))}
                        for i,group in enumerate(groups))
    policy=('Empty period/category counts are zero.' if counting else
            'Sums skip missing amounts. Cells without a usable amount stay undefined, including empty periods.')
    return {'analysis_kind':'calendar_aggregate','columns':[label,category,name],'data':data,'row_count':len(data),
            'analysis_context':state,'source_observation_count':len(observations),
            'units':{name:metric['unit']} if metric.get('unit') else {},
            'verification':{'annual_totals':{str(year):number(annual.get(year,empty)) for year in years},
                            'matched_row_count':len(observations),'empty_period_policy':policy,
                            'category_count':len(groups),'missing_category_count':sum(key[0]=='missing' for key in keys),
                            'missing_measure_count':int(observations.Value.isna().sum())},
            'calendar_chart':{'x':label,'category':category,'series':[name],'grain':grain},
            'data_types':{label:'category',category:'category',name:'integer' if counting else 'float'}}


def expression_text(node):
    if 'column' in node:return node['column']
    if 'value' in node:return str(node['value'])
    symbol={'multiply':'×','subtract':'−','add':'+'}[node['op']]
    return '('+f' {symbol} '.join(expression_text(arg) for arg in node['args'])+')'


def explanation(result):
    state=result['analysis_context'];metric=state['metric']
    formula='row count' if metric['aggregation']=='count' else expression_text(metric['expression'])
    columns=result['columns'];rows=['| '+' | '.join(columns)+' |','|'+'---|'*len(columns)]
    for row in result['data']:rows.append('| '+' | '.join(f'{row[c]:,.2f}' if isinstance(row[c],float) else str(row[c]) for c in columns)+' |')
    totals='; '.join(f'{year}: '+('undefined' if value is None else f'{value:,.2f}')
                    for year,value in result['verification']['annual_totals'].items())
    return (f"{metric['name']} by calendar {state['grain']} for {', '.join(map(str,state['years']))}. "
            f"Calculation: {metric['aggregation']} of {formula}. Source observations: {result['source_observation_count']:,}.\n\n"+'\n'.join(rows)+
            f"\n\nAnnual totals: {totals}. {result['verification']['empty_period_policy']}")
