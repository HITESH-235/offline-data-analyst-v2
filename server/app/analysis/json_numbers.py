"""JSON decoding that refuses decimal tokens whose value changes as a float."""
import json
import math
from decimal import Decimal, InvalidOperation


class UnrepresentableJSONNumber(ValueError):
    """A JSON decimal cannot pass through the application's numeric contract."""


def _parse_float(token):
    try:
        exact = Decimal(token)
        value = float(exact)
    except (InvalidOperation, OverflowError, ValueError):
        raise UnrepresentableJSONNumber('A JSON decimal literal is outside the supported numeric representation.') from None
    if not math.isfinite(value) or Decimal(str(value)) != exact:
        raise UnrepresentableJSONNumber(
            f'JSON decimal literal {token!r} cannot be represented without changing its value; '
            'the plan was rejected before confirmation or calculation.'
        )
    return value


def _parse_constant(token):
    raise UnrepresentableJSONNumber(f'Non-finite JSON number {token!r} is unsupported.')


def loads(text):
    """Parse JSON only when each decimal retains its numeric value at the float boundary."""
    return json.loads(text, parse_float=_parse_float, parse_constant=_parse_constant)
