"""Bounded, selected-table category evidence from cached profile frequencies."""
import json
import math
import re
from decimal import Decimal


PROFILE_TOP_LIMIT = 15
MAX_CARDINALITY = 12
PROMPT_VALUES_PER_COLUMN = 6
PROMPT_COLUMN_LIMIT = 4
PROMPT_CATEGORY_BYTES = 384

_PRIVATE_FIELDS = set("""
id identifier key uuid guid identifierlike serial name person user username customer employee patient
email mail phone telephone mobile address street postcode postal zip birth dob ssn passport tax
driver licence license account routing iban card bank password passwd pwd login hash token secret credential
auth salary diagnosis ethnicity religion gender sex race orientation health medical ip mac
description text note notes comment comments message feedback remarks body content bio transcript
""".split())


def category_type(dtype):
    kind = str(dtype).upper().split('(', 1)[0]
    if kind in {'VARCHAR', 'CHAR', 'TEXT', 'STRING', 'ENUM'}:
        return 'text'
    if kind in {'BOOLEAN', 'BOOL'}:
        return 'boolean'
    if kind in {'TINYINT', 'SMALLINT', 'INTEGER', 'INT', 'BIGINT', 'HUGEINT', 'UTINYINT', 'USMALLINT',
                'UINTEGER', 'UBIGINT', 'UHUGEINT'}:
        return 'integer'
    if kind in {'FLOAT', 'DOUBLE', 'REAL', 'DECIMAL', 'NUMERIC'}:
        return 'number'
    return None


def profile_category_values(rows):
    """Keep scalar types returned by DuckDB, including exact JSON-safe decimals."""
    values = []
    for value, _ in rows:
        if isinstance(value, Decimal):
            if not value.is_finite():
                return None
            number = float(value)
            if not math.isfinite(number) or Decimal(str(number)) != value:
                return None
            value = number
        if type(value) not in (str, bool, int, float) or (type(value) is float and not math.isfinite(value)):
            return None
        values.append(value)
    return values


def _safe_label(name):
    name = re.sub(r'(?<=[a-z0-9])(?=[A-Z])', ' ', name)
    return not _PRIVATE_FIELDS.intersection(re.findall(r'[a-z]+', name.lower()))


def _safe_value(value, kind):
    if kind == 'text':
        return (type(value) is str and 0 < len(value) <= 32
                and re.fullmatch(r'[^\W\d_][^\W_]*(?:[ _-][^\W_]+){0,3}', value)
                and not re.search(r'\d{4}|[a-fA-F0-9]{16}|\b(?:bearer|password|secret|token)\b', value, re.I))
    if kind == 'boolean':
        return type(value) is bool
    if kind == 'integer':
        return type(value) is int and abs(value) <= 999
    if kind == 'number':
        return type(value) in (int, float) and math.isfinite(value) and abs(value) <= 999
    return False


def observed_category_context(profile, catalog):
    """Render only the selected table's eligible cached categories."""
    selected = profile.get('dataset_id')
    if not selected:
        return ''
    info = catalog.get('tables', {}).get(selected, {})
    documented = info.get('documented_semantics') or profile.get('documented_semantics') or {}
    excluded = set(documented.get('sensitive_columns') or []) | set(documented.get('identifier_columns') or [])
    from app.analysis.relationships import pairs
    for edge in catalog.get('relationships', []):
        for index, side in enumerate(('from', 'to')):
            if edge.get(side+'_table') == selected:
                excluded.update(pair[index] for pair in pairs(edge))

    entries = {}
    heading = ('Observed non-null values (default source only; complete or sample). '
               'Use direct readable matches. Clarify opaque codes without a documented mapping: ')
    summaries = profile.get('categorical_summary', {})
    for column in profile.get('columns', []):
        summary = summaries.get(column, {})
        if column in excluded or not _safe_label(column) or summary.get('is_identifier_like') is not False:
            continue
        kind = category_type(profile.get('data_types', {}).get(column))
        values = summary.get('observed_values')
        if values is None and kind == 'text':
            # Old profiles stringify frequency values. Only text columns can
            # use that cache without reconstructing or guessing their type.
            values = [item.get('value') for item in summary.get('top_frequent_values', [])]
        # The frequency query returns up to PROFILE_TOP_LIMIT distinct groups.
        # Fewer rows prove the exact non-null domain, independent of estimates.
        if not isinstance(values, list) or not 0 < len(values) <= MAX_CARDINALITY:
            continue
        if not all(_safe_value(value, kind) for value in values):
            continue
        candidate = {**entries, column: {
            'coverage': 'complete' if len(values) <= PROMPT_VALUES_PER_COLUMN else 'sample',
            'values': values[:PROMPT_VALUES_PER_COLUMN],
        }}
        text = heading + json.dumps(candidate, ensure_ascii=False, separators=(',', ':')) + '\n'
        if len(text.encode('utf-8')) <= PROMPT_CATEGORY_BYTES:
            entries = candidate
            if len(entries) >= PROMPT_COLUMN_LIMIT:
                break
    if not entries:
        return ''
    return heading + json.dumps(entries, ensure_ascii=False, separators=(',', ':')) + '\n'
