"""Deterministic calendar-month revenue from a resolved line-item dataframe."""
import pandas as pd
from app.analysis.filtering import filter_data, parse_dates
from app.analysis.calendar import evaluate, period_sums
from app.analysis.checked_numeric import display_number, numeric_series, reduce_numeric


def calculate_monthly_revenue(df, parameters):
    fields = {'year','date_column','unit_price_column','quantity_column','discount_column'}
    if not isinstance(parameters,dict) or set(parameters) != fields:
        raise ValueError('monthly_revenue requires year, date_column, unit_price_column, quantity_column, and discount_column separately.')
    year = parameters['year']
    if not isinstance(year,int) or isinstance(year,bool) or not 1678 <= year <= 2260:
        raise ValueError('year must be an integer between 1678 and 2260.')
    for key in fields - {'year'}:
        if not isinstance(parameters[key], str) or parameters[key] not in df.columns:
            raise ValueError(f'Unknown {key}: {parameters[key]!r}. Available columns: {list(df.columns)}')
    df = df.reset_index(drop=True)
    date_column = parameters['date_column']
    dates = parse_dates(df[date_column],date_column)
    if dates.isna().any():
        raise ValueError(f'Monthly calculation cannot silently discard missing {date_column!r} values.')
    filters = [{'column':date_column,'operator':'>=','value':f'{year}-01-01','value_type':'date'},
               {'column':date_column,'operator':'<','value':f'{year+1}-01-01','value_type':'date'}]
    selected = filter_data(df,filters)
    discount = numeric_series(selected[parameters['discount_column']])
    if not discount.dropna().between(0,1).all():
        raise ValueError('Discount must be a fraction between 0 and 1.')
    expression = {'op':'multiply','args':[{'column':parameters['unit_price_column']},
                  {'column':parameters['quantity_column']},
                  {'op':'subtract','args':[{'value':1},{'column':parameters['discount_column']}]}]}
    values = evaluate(expression,selected)
    observations = pd.DataFrame({'Month':dates.loc[selected.index].dt.strftime('%Y-%m'), 'Value':values})
    monthly = period_sums(observations,'Month')
    total = reduce_numeric(values,'sum') if len(values) else 0
    display_number(total)
    return {'analysis_kind':'monthly_revenue', 'columns':['Month','Revenue'],
            'data':[{'Month':month,'Revenue':value} for month,value in monthly.items()],
            'row_count':len(monthly), 'data_types':{'Month':'date','Revenue':'float'},
            'visualization_blueprint':{'chart_type':'line','x':'Month','y':'Revenue','title':f'Monthly revenue for {year}'},
            'verification':{'year':year,'input_row_count':len(df),'matched_row_count':len(selected),
                            'date_min':dates.min().isoformat() if len(dates) else None,
                            'date_max':dates.max().isoformat() if len(dates) else None,
                            'filters':filters,'formula':f"{parameters['unit_price_column']} * {parameters['quantity_column']} * (1 - {parameters['discount_column']})",
                            'total_revenue':total}}


def explanation(result):
    facts = result['verification']
    if not facts['matched_row_count']:
        return f"The validated date filter found no source observations for {facts['year']}. Full input date range: {facts['date_min']} to {facts['date_max']}. No monthly revenue was calculated."
    return (f"Calculated monthly revenue for {facts['year']} from {facts['matched_row_count']:,} source observations, "
            f"using {facts['formula']}. The result contains {result['row_count']} calendar months in chronological order. "
            f"Total revenue: {facts['total_revenue']:,.2f}. Open result to inspect the monthly table and line chart.")
