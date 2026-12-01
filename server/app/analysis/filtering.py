"""Validated filters: no predicate may be ignored or silently coerced away."""
import math
from operator import eq, ge, gt, le, lt, ne
import re
import pandas as pd
from pandas.api.types import is_bool_dtype, is_datetime64_any_dtype, is_numeric_dtype

OPERATORS = {'==', '!=', '>', '<', '>=', '<=', 'contains', 'in'}
COMPARISONS = {'==': eq, '!=': ne, '>': gt, '<': lt, '>=': ge, '<=': le}
EXAMPLE = 'Use exact supplied column names, supported operators, and explicit typed literal values; calendar-date operands must be declared.'
ISO_DATE = re.compile(r'^\d{4}-\d{2}-\d{2}(?:[T ].*)?$')
EXACT_FLOAT_INTEGER = 1 << 53
SQLITE_INTEGER_LIMIT = 1 << 63


def parse_dates(series, column):
    """Parse all non-null dates, including mixed ISO dates/timestamps, or fail."""
    values = series.dropna()
    if not is_datetime64_any_dtype(series) and not values.map(lambda value: isinstance(value, str) and bool(ISO_DATE.fullmatch(value))).all():
        raise ValueError(f"Column {column!r} contains non-ISO or invalid dates. No dates were silently discarded.")
    try:
        return pd.to_datetime(series, format='mixed', errors='raise', utc=True)
    except (TypeError, ValueError, OverflowError) as error:
        raise ValueError(f"Cannot parse dates in {column!r}: {error}. No dates were silently discarded.") from None


def _sqlite_storage_filter(series, column, operator, kind, values):
    # SQLite storage classes have already been preserved in this object array.
    # Match explicit literal types without pandas re-inferring the value type.
    types = {'number': (int, float), 'string': (str,)}.get(kind, ())
    if (operator not in ('==', 'in') or not types or
            any(type(value) not in types or (type(value) is float and not math.isfinite(value))
                for value in values)):
        raise ValueError(f'Mixed SQLite storage types or binary values in {column!r} require an '
                         'explicit number or string equality or membership filter.')
    literals = set(values)
    return series.map(lambda item: type(item) in types and item in literals)


def _numeric_literal(series, operator, values):
    """Compare the stored binary64 values exactly, with no rounding or tolerance.

    A fractional JSON literal reaches here only when its decimal round-trips
    through binary64 unchanged. Source floats are compared as stored. Keep
    integer comparisons exact even when a column contains binary64 values.
    """
    if series.dtype.kind == 'i':
        compatible = all(-SQLITE_INTEGER_LIMIT <= value < SQLITE_INTEGER_LIMIT and
                         (type(value) is int or value.is_integer()) for value in values)
        convert = int
    elif series.dtype.kind == 'f':
        compatible = all(type(value) is float or abs(value) <= EXACT_FLOAT_INTEGER for value in values)
        convert = float
    else:
        compatible = False
    if compatible:
        literals = [convert(value) for value in values]
        return series.isin(literals) if operator == 'in' else COMPARISONS[operator](series, literals[0])

    # Comparing Python int and float objects preserves the integer's precision.
    if operator == 'in':
        matches = set(values).__contains__
    else:
        compare, value = COMPARISONS[operator], values[0]

        def matches(item):
            return compare(item, value)

    return pd.Series((pd.notna(item) and matches(item) for item in series.astype(object)),
                     index=series.index, dtype=bool)


def _numeric_columns(left, right, compare):
    compare_objects = left.dtype.kind == 'O' or right.dtype.kind == 'O'
    if not compare_objects and left.dtype.kind != right.dtype.kind:
        integers = left if left.dtype.kind == 'i' else right
        compare_objects = ((integers < -EXACT_FLOAT_INTEGER) | (integers > EXACT_FLOAT_INTEGER)).any()
    if compare_objects:
        return pd.Series((pd.notna(a) and pd.notna(b) and compare(a, b)
                          for a, b in zip(left.astype(object), right.astype(object))),
                         index=left.index, dtype=bool)
    return compare(left, right)


def _numeric_column(df, series, *, explicitly_numeric=False):
    if is_numeric_dtype(series):
        return True
    if not df.attrs.get('exact_file_values'):
        return False
    values = series.dropna()
    if values.empty:
        # An explicitly numeric predicate over an all-null file column has a
        # well-defined empty population even when the reader inferred strings.
        return explicitly_numeric
    return (series.dtype.kind == 'O' and values.map(
        lambda item: type(item) is int or type(item) is float and math.isfinite(item)).all())


def _predicate(df, condition):
    if isinstance(condition,dict) and 'value_column' in condition:
        return column_comparison(df,condition)
    if not isinstance(condition, dict) or not {'column', 'operator', 'value'} <= condition.keys() or set(condition) - {'column','operator','value','value_type','date_part'}:
        raise ValueError(f'Each filter requires column, operator, and value; optional value_type is supported. {EXAMPLE}')
    column, operator, value = condition['column'], condition['operator'], condition['value']
    if not isinstance(column, str) or column not in df.columns:
        raise ValueError(f'Unknown filter column {column!r}. Available columns: {list(df.columns)}. {EXAMPLE}')
    if not isinstance(operator, str) or operator not in OPERATORS:
        raise ValueError(f'Unsupported filter operator {operator!r}. Supported: {sorted(OPERATORS)}. {EXAMPLE}')
    kind = condition.get('value_type')
    if kind not in (None, 'date', 'number', 'string', 'boolean'):
        raise ValueError(f'Unsupported value_type {kind!r}. Use date, number, string, or boolean.')
    if operator == 'in' and not isinstance(value, list):
        raise ValueError(f"Filter 'in' requires a list of values. {EXAMPLE}")
    series = df[column]
    values = value if operator == 'in' else [value]
    if any(isinstance(item, (dict, list)) for item in values):
        raise ValueError(f'Filter values must be scalars. {EXAMPLE}')
    if value is None and operator in ('==', '!='):
        return series.isna() if operator == '==' else series.notna()
    if df.attrs.get('sqlite_join_values') and series.dtype == object:
        return _sqlite_storage_filter(series, column, operator, kind, values)
    if kind == 'string' and not isinstance(series.dtype, pd.StringDtype):
        if not series.dropna().map(lambda item: isinstance(item, str)).all():
            raise ValueError(f'Column {column!r} is not text.')
    date_filter = kind == 'date' or (kind != 'string' and (
        is_datetime64_any_dtype(series) or (operator != 'contains' and bool(values)
            and all(isinstance(item, str) and ISO_DATE.fullmatch(item) for item in values))))
    if date_filter:
        if isinstance(value,str) and value in df.columns:
            raise ValueError(f'{value!r} names a column, not an ISO date literal. Use value_column instead of value, with value_type="date" and date_part="date" for calendar-date comparison. Use comparison_summary for numerator, denominator and percentage.')
        if operator == 'contains':
            raise ValueError('contains is not a date comparison.')
        series = parse_dates(series, column)
        if condition.get('date_part')=='date':series=series.dt.normalize()
        try:
            converted = pd.to_datetime(values, format='mixed', errors='raise', utc=True)
        except (TypeError, ValueError, OverflowError):
            raise ValueError(f'Invalid date filter values for {column!r}. {EXAMPLE}') from None
        if condition.get('date_part')=='date':converted=converted.normalize()
        if converted.isna().any():
            raise ValueError('Date comparison values cannot be null.')
        value = list(converted) if operator == 'in' else converted[0]
    elif kind == 'boolean' or (kind != 'string' and is_bool_dtype(series)):
        if not is_bool_dtype(series) and not series.dropna().map(lambda item: isinstance(item,bool)).all():
            raise ValueError(f'Column {column!r} is not boolean.')
        if not all(isinstance(item, bool) for item in values) or operator not in ('==','!=','in'):
            raise ValueError('Boolean filters require boolean values and ==, !=, or in.')
    elif kind == 'number' or (kind != 'string' and _numeric_column(df, series)):
        if not _numeric_column(df, series, explicitly_numeric=kind == 'number'):
            raise ValueError(f'Column {column!r} is not numeric.')
        if operator == 'contains' or not all(type(item) is int or (type(item) is float and math.isfinite(item))
                                             for item in values):
            raise ValueError(f'Numeric filter on {column!r} requires finite JSON numbers, not expressions or text.')
        if df.attrs.get('sqlite_join_values') or df.attrs.get('exact_file_values'):
            return (_numeric_literal(series, operator, values) & series.notna()).fillna(False)
    elif operator == 'contains':
        if not isinstance(value, str):
            raise ValueError('contains requires a string value.')
        return series.astype('string').str.contains(value, case=False, regex=False, na=False)
    elif operator not in ('==', '!=', 'in'):
        raise ValueError(f'Ordered text comparison on {column!r} is unsupported. For dates, use ISO date values and value_type="date".')
    elif not all(isinstance(item,str) for item in values):
        raise ValueError(f'Text filter on {column!r} requires string values.')
    try:
        if operator == 'in': mask = series.isin(value)
        else: mask = COMPARISONS[operator](series, value)
        return (mask & series.notna()).fillna(False)
    except (TypeError, ValueError) as error:
        raise ValueError(f'Cannot apply filter on {column!r}: {error}. {EXAMPLE}') from None


def column_comparison(df,condition):
    allowed={'column','operator','value_column','value_type','date_part'}
    if set(condition)-allowed or not {'column','operator','value_column'}<=set(condition):
        raise ValueError('Column comparisons require column/operator/value_column, optional value_type/date_part; never supply both value and value_column.')
    left,right=condition['column'],condition['value_column'];op=condition['operator']
    if left not in df or right not in df:raise ValueError(f'Unknown comparison column. Available: {list(df.columns)}')
    if op not in COMPARISONS:raise ValueError('Column comparisons support >, <, >=, <=, ==, !=.')
    a,b=df[left],df[right]
    kind=condition.get('value_type');part=condition.get('date_part')
    if part not in (None,'date'):raise ValueError('date_part must be date or omitted.')
    if kind=='date':
        a,b=parse_dates(a,left),parse_dates(b,right)
        if part=='date':a,b=a.dt.normalize(),b.dt.normalize()
    elif (kind in (None, 'number') and _numeric_column(df, a, explicitly_numeric=kind == 'number')
          and _numeric_column(df, b, explicitly_numeric=kind == 'number')):
        if part:raise ValueError('date_part requires value_type=date.')
    else:raise ValueError('Column references require numeric columns or explicit value_type=date. Strings remain literal values unless value_column is supplied.')
    compare = COMPARISONS[op]
    if kind != 'date' and (df.attrs.get('sqlite_join_values') or df.attrs.get('exact_file_values')):
        if kind == 'number' and (not a.notna().any() or not b.notna().any()):
            return pd.Series(False, index=df.index)
        mask = _numeric_columns(a, b, compare)
    else:
        mask = compare(a, b)
    return (mask & a.notna() & b.notna()).fillna(False)


def filter_data(df, filters):
    if not isinstance(filters, list):
        raise ValueError(f'filters must be a list of predicates (empty means no predicates). {EXAMPLE}')
    from app.analysis.operations import validate
    filters=validate('filtering',{'filters':filters},'$.filtering').get('filters',[])
    # Validate every predicate against the full schema, even if another matches no rows.
    masks = [_predicate(df, condition) for condition in filters]
    mask = pd.Series(True, index=df.index)
    for predicate in masks:
        mask &= predicate
    return df.loc[mask].copy()
