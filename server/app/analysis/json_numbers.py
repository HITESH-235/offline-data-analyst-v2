"""Decode plan numbers before they can be rounded by the JSON parser."""
import json
import math
from decimal import Decimal, InvalidOperation


class UnrepresentableJSONNumber(ValueError):
    """A JSON number cannot pass through the application's numeric contract."""


def _reject(token):
    raise UnrepresentableJSONNumber(
        f'JSON number {token!s} cannot be represented without changing its value; '
        'the plan was rejected before confirmation or calculation.'
    )


def _decimal(token):
    try:
        return Decimal(token)
    except InvalidOperation:
        _reject(token)


def _finite_float(value):
    result = float(value)
    if not math.isfinite(result):
        _reject(value)
    return result


def _predicate_number(value):
    # Prefer exact integers within the signed 64-bit range. Outside that
    # range accept only exact binary64 values. Serialize integral values as
    # integers so JSON stores every digit, even at the binary64 boundary.
    if -(2**63) <= value < 2**63 and value == value.to_integral_value():
        return int(value)
    result = _finite_float(value)
    if result.is_integer():
        if Decimal.from_float(result) != value:
            _reject(value)
        return int(value)
    # A fractional predicate denotes a decimal in the shortest round-trip
    # binary64 vocabulary. Admit it only if the float's canonical JSON
    # spelling denotes exactly the input decimal. Thus 19.990 and 1999e-2
    # store as 19.99, while a distinct literal that rounds to 19.99 is rejected.
    # With a binary64 source, compare the corresponding stored float exactly.
    if Decimal(str(result)) != value:
        _reject(value)
    return result


def _normalize(value, *, predicate=False):
    if isinstance(value, dict):
        is_predicate = 'column' in value and 'operator' in value
        return {key: _normalize(item, predicate=is_predicate and key == 'value')
                for key, item in value.items()}
    if isinstance(value, list):
        return [_normalize(item, predicate=predicate) for item in value]
    if predicate and (type(value) is int or isinstance(value, Decimal)):
        return _predicate_number(Decimal(value))
    if isinstance(value, Decimal):
        # Other plan fields, such as divisors, keep the existing real
        # arithmetic contract. It admits ordinary round-trip decimals.
        result = _finite_float(value)
        if Decimal(str(result)) != value:
            _reject(value)
        return result
    return value


def _parse_constant(token):
    raise UnrepresentableJSONNumber(f'Non-finite JSON number {token!r} is unsupported.')


def loads(text, *, object_pairs_hook=None):
    return _normalize(json.loads(text, parse_float=_decimal, parse_constant=_parse_constant,
                                 object_pairs_hook=object_pairs_hook))
