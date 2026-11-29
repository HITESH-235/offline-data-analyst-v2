"""Arithmetic on validated source numbers, with explicit precision limits."""
import math
from numbers import Integral, Real
from operator import add, mul, sub

import pandas as pd
from pandas.api.types import is_float_dtype, is_integer_dtype

INTEGER_MIN = -(2**63)
INTEGER_MAX = 2**63 - 1
DISPLAY_INTEGER_MAX = 2**53 - 1
OPERATIONS = {'add': add, 'subtract': sub, 'multiply': mul}


def number(value):
    if isinstance(value, Integral) and not isinstance(value, bool):
        value = int(value)
        if INTEGER_MIN <= value <= INTEGER_MAX:
            return value
        raise ValueError('Numeric calculation exceeds the supported 64-bit integer range.')
    if isinstance(value, Real) and not isinstance(value, (bool, Integral)):
        value = float(value)
        if math.isfinite(value):
            return value
        raise ValueError('Numeric calculation contains a non-finite value.')
    raise ValueError('Arithmetic requires numeric values. Text and booleans are unsupported.')


def numeric_series(series):
    usable = series.dropna()
    if is_integer_dtype(series):
        if len(usable) and (int(usable.min()) < INTEGER_MIN or int(usable.max()) > INTEGER_MAX):
            raise ValueError('Numeric calculation exceeds the supported 64-bit integer range.')
    elif is_float_dtype(series):
        import numpy as np
        if not np.isfinite(usable.to_numpy(dtype=float)).all():
            raise ValueError('Numeric calculation contains a non-finite value.')
    else:
        for item in usable:
            number(item)
    return series


def _real(value):
    if type(value) is int and abs(value)>DISPLAY_INTEGER_MAX:
        raise ValueError('Real arithmetic would lose an exact integer. Use integer operands or a smaller range.')
    return float(value)


def require_real_precision(series):
    """Guard operations whose implementation converts source values to binary64."""
    if is_integer_dtype(series):
        values = series.dropna()
        if not len(values) or max(abs(int(values.min())),abs(int(values.max()))) <= DISPLAY_INTEGER_MAX:
            return
    elif is_float_dtype(series):
        return
    for value in series.dropna():
        _real(number(value))


def reduce_numeric(series, operation):
    usable = series.dropna()
    if usable.empty:
        return None
    if operation in {'min', 'max'}:
        return number(getattr(usable, operation)())
    if is_integer_dtype(usable):
        # Prove the vector reduction cannot wrap before using it.
        bound = max(abs(int(usable.min())), abs(int(usable.max())))
        total = int(usable.sum()) if bound * len(usable) <= INTEGER_MAX else sum(map(int, usable))
    else:
        values = [number(value) for value in usable]
        if all(type(value) is int for value in values):
            total = sum(values)
        else:
            try:
                total = math.fsum(_real(value) for value in values)
            except OverflowError as error:
                raise ValueError('Numeric sum exceeds the finite real range.') from error
    total = number(total)
    return combine('divide', total, len(usable)) if operation == 'mean' else total


def combine(operation, left, right):
    if pd.isna(left) or pd.isna(right):
        return None
    left, right = number(left), number(right)
    if operation == 'divide':
        if not right:
            raise ValueError('Numeric division requires a nonzero divisor.')
        if type(left) is type(right) is int and left % right == 0:
            return number(left // right)
        return number(_real(left) / _real(right))
    if type(left) is not type(right):
        left, right = _real(left), _real(right)
    return number(OPERATIONS[operation](left, right))


def display_number(value):
    if isinstance(value, Integral) and not isinstance(value, bool) and abs(int(value)) > DISPLAY_INTEGER_MAX:
        raise ValueError('An exact integer in the result is outside the range the result viewer can display safely.')
    if isinstance(value, Real) and not isinstance(value, Integral) and not math.isfinite(value):
        raise ValueError('The result contains a non-finite number.')


def check_display_values(value):
    if isinstance(value, dict):
        for item in value.values():
            check_display_values(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            check_display_values(item)
    else:
        display_number(value)


def read_numeric_csv(path, *, nrows=None):
    # Parsing a column of integer and real tokens as floats can lose an
    # integer before calculation even starts. Keep risky columns as objects.
    frame = pd.read_csv(path, nrows=nrows, dtype='string')
    for column, raw in frame.items():
        try:
            parsed = pd.to_numeric(raw, errors='raise', dtype_backend='numpy_nullable')
        except ValueError:
            values = raw.str.lower()
            if values.dropna().isin(['true','false']).all():
                frame[column] = values.map({'true':True,'false':False}).astype('boolean')
            continue
        if is_float_dtype(parsed):
            stripped = raw.str.strip()
            integers = stripped.str.fullmatch(r'[+-]?[0-9]+',na=False)
            long_integers = stripped[integers & (stripped.str.len() >= 16)]
            if any(abs(int(token)) > DISPLAY_INTEGER_MAX for token in long_integers):
                parsed = pd.Series([None if pd.isna(token) else int(token) if integer else float(token)
                                    for token,integer in zip(stripped,integers)], dtype=object,index=raw.index)
        frame[column] = parsed
    return frame
