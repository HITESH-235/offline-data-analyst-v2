"""Sum each child at its declared entity key before attaching it to the parent."""
from collections import defaultdict
from contextlib import closing
import math
from numbers import Integral, Real
import sqlite3

import pandas as pd

from app.analysis.entity_sources import catalog_database, key_family, quote, verify_foreign_keys, verify_snapshot_keys
from app.analysis.filtering import filter_data
from app.analysis.relationships import verify_sqlite_foreign_keys
from app.analysis.source_units import documented_unit
from app.services.request_control import checkpoint


def _filters_columns(filters):
    return {rule[field] for rule in filters for field in ('column', 'value_column') if rule.get(field)}


def resolve_source(parameters, source, catalog):
    from app.services.planned_analysis import join_identity

    parent, key = parameters['parent_table'], parameters['entity_key']
    children = parameters['children']
    tables = [parent, *(child['table'] for child in children)]
    databases = {table.split('::', 1)[0] for table in tables if '::' in table}
    if len(databases) != 1 or any('::' not in table for table in tables):
        raise ValueError('Entity rollup requires explicit tables from one SQLite database.')
    if source.get('database') and source['database'] not in databases:
        raise ValueError('Entity rollup source database conflicts with its tables.')
    supplied = source['tables']
    if len(set(supplied)) != len(supplied) or set(supplied) - set(tables):
        raise ValueError('Entity rollup has duplicate or conflicting source tables.')

    edges = [{'from_table': child['table'], 'from_column': child['foreign_key'],
              'to_table': parent, 'to_column': key} for child in children]
    given = join_identity(source.get('join_keys', []))
    if len(set(given)) != len(given) or not set(given) <= set(join_identity(edges)):
        raise ValueError('Entity rollup relationships must connect each child foreign key directly to the parent key.')
    available = {t: set(info.get('columns', [])) for t, info in catalog.get('tables', {}).items()}
    required = {parent: {key, *(value['column'] for value in parameters.get('parent_values', []))}
                | _filters_columns(parameters.get('filters', []))}
    for child in children:
        required[child['table']] = {child['foreign_key'], child['column']} | _filters_columns(child.get('filters', []))
    for table, columns in required.items():
        if table not in available or columns - available[table]:
            raise ValueError(f'Entity rollup references an unknown table or column in {table}: '
                             + ', '.join(sorted(columns - available.get(table, set()))))
    published_edges = catalog.get('relationships', [])
    if not all(any(all(rel.get(k) == v for k, v in edge.items()) for rel in published_edges) for edge in edges):
        raise ValueError('Entity rollup requires a declared foreign key for each child in the catalog.')
    verify_foreign_keys(tables, edges, unique_parent=True)
    return {'tables': tables, 'join_keys': edges}


def load_frames(tables, edges, *, unique_parent):
    """Read the participating tables from one SQLite snapshot."""
    path, names = catalog_database(tables)
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('BEGIN')
        db.execute('SELECT name FROM sqlite_master').fetchall()
        verify_snapshot_keys(db, names, edges, unique_parent=unique_parent)
        verify_sqlite_foreign_keys(db, (names[edge['from_table']] for edge in edges))
        frames = {}
        for name, table in names.items():
            checkpoint()
            frames[name] = pd.read_sql_query('SELECT * FROM ' + quote(table), db,
                                            coerce_float=False, dtype_backend='numpy_nullable')
    return frames


def _json_value(value, column):
    if pd.isna(value):
        return None
    if isinstance(value, Integral):
        return int(value)
    if isinstance(value, Real) and math.isfinite(value):
        return float(value)
    if isinstance(value, str):
        return value
    raise ValueError(f'Unsupported or non-finite value in {column!r}.')


def _sum_by_entity(frame, child, parent_keys, parent_type, selected_keys):
    fk, column = child['foreign_key'], child['column']
    raw_keys = frame[fk]
    child_type = key_family(raw_keys)
    if parent_type and child_type and child_type != parent_type:
        raise ValueError(f'Child key {child["table"]}.{fk} has an incompatible type.')
    if raw_keys.isna().any() or not raw_keys.isin(parent_keys).all():
        raise ValueError(f'Child key {child["table"]}.{fk} contains null or orphan references.')

    filtered = filter_data(frame, child.get('filters', []))
    matched = filtered.loc[filtered[fk].isin(selected_keys)]
    amounts = defaultdict(list)
    for index, (entity, raw) in enumerate(zip(matched[fk], matched[column])):
        if index % 2048 == 0:
            checkpoint()
        value = _json_value(raw, column)
        if value is not None and not isinstance(value, (int, float)):
            raise ValueError(f'Child sum {child["table"]}.{column} requires numeric amounts or null.')
        amounts[entity].append(value)

    sums = {}
    missing_rows = all_missing = affected = 0
    for entity, values in amounts.items():
        usable = [value for value in values if value is not None]
        missing = len(values) - len(usable)
        missing_rows += missing
        all_missing += not usable
        affected += bool(missing)
        if not usable or (missing and child['missing_amounts'] == 'propagate'):
            sums[entity] = None
        else:
            total = sum(usable) if all(isinstance(value, int) for value in usable) else math.fsum(usable)
            sums[entity] = _json_value(total, column)
    audit = {**child, 'operation': 'sum', 'input_rows': len(frame), 'filtered_rows': len(filtered),
             'matching_rows': len(matched), 'entities_with_matches': len(sums),
             'unmatched_entities': len(selected_keys) - len(sums), 'missing_amount_rows': missing_rows,
             'entities_with_missing_amounts': affected, 'entities_with_all_amounts_missing': all_missing}
    return sums, audit


def _derived_definition(parameters):
    formula = parameters.get('derived')
    if not formula:
        return None
    from app.services.metadata_service import MetadataService

    catalog = MetadataService.get_catalog_index().get('tables', {})
    inputs = {v['label']: (parameters['parent_table'], v, 'parent_value') for v in parameters.get('parent_values', [])}
    inputs.update({v['label']: (v['table'], v, 'sum') for v in parameters['children']})
    operands = []
    for side in ('left', 'right'):
        label = formula[side]
        table, value, operation = inputs[label]
        documented = documented_unit(catalog, table, value['column'])
        declared = (value.get('unit') or '').strip()
        if documented and declared and documented != declared:
            raise ValueError(f'Derived operand {label!r} declares {declared!r} but its source unit is {documented!r}.')
        unit = documented or declared
        if not unit:
            raise ValueError(f'Derived operand {label!r} requires an established unit from the request or catalog.')
        operands.append({'label': label, 'operation': operation, 'source_table': table,
                         'source_column': value['column'], 'unit': unit})
    left, right = operands
    if left['unit'] != right['unit']:
        raise ValueError(f'Derived operands have incompatible units: {left["unit"]!r} and {right["unit"]!r}.')
    return {**formula, 'unit': left['unit'], 'operands': operands}


def _apply_derived(rows, derived):
    left, right, output = (derived[key] for key in ('left', 'right', 'label'))
    adding = derived['operation'] == 'add'
    undefined = 0
    for index, row in enumerate(rows):
        if index % 2048 == 0:
            checkpoint()
        a,b = row[left],row[right]
        if any(value is not None and not isinstance(value, (int,float)) for value in (a,b)):
            raise ValueError(f'Derived measure {output!r} requires numeric inputs.')
        if a is None or b is None:
            undefined += 1
            row[output] = None
        else:
            row[output] = _json_value(a+b if adding else a-b, output)
    return undefined


def calculate(frames, parameters):
    p = parameters
    derived = _derived_definition(p)
    parent_name, key = p['parent_table'], p['entity_key']
    if not isinstance(frames, dict) or set(frames) != {parent_name, *(child['table'] for child in p['children'])}:
        raise ValueError('Entity rollup requires separate raw frames for the parent and each child.')
    parent = frames[parent_name]
    if parent[key].isna().any() or parent[key].duplicated().any():
        raise ValueError(f'Parent entity key {parent_name}.{key} must be unique and nonnull before filtering.')
    key_type = key_family(parent[key])
    selected = filter_data(parent, p.get('filters', [])).sort_values(key, kind='stable')
    selected_keys = set(selected[key])
    parent_values = p.get('parent_values', [])
    columns = [key, *(value['label'] for value in [*parent_values, *p['children']])]
    rows = [{key: _json_value(entity, key), **{value['label']: _json_value(raw, value['column'])
             for value, raw in zip(parent_values, values)}}
            for entity, *values in selected[[key, *(value['column'] for value in parent_values)]].itertuples(index=False, name=None)]
    child_audits = []
    for child in p['children']:
        checkpoint()
        sums, audit = _sum_by_entity(frames[child['table']], child, parent[key], key_type, selected_keys)
        default = 0 if child['no_match'] == 'zero' else None
        for row in rows:
            row[child['label']] = sums.get(row[key], default)
        child_audits.append(audit)

    units = {value['label']: value['unit'] for value in [*parent_values, *p['children']] if value.get('unit')}
    provenance = {value['label']: {'operation': 'parent_value', 'source_table': parent_name, 'source_column': value['column']}
                  for value in parent_values}
    provenance.update({child['label']: {'operation': 'sum', 'source_table': child['table'], 'source_column': child['column'],
                                       'foreign_key': child['foreign_key']} for child in p['children']})
    result = {'analysis_kind': 'entity_rollup', 'columns': columns, 'data': rows, 'row_count': len(rows),
              'units': units, 'measure_provenance': provenance, 'source_observation_count': len(selected),
              'result_scope': {'full_group_count': len(selected), 'returned_row_count': len(rows), 'limit': None,
                               'sort_by': key, 'ascending': True},
              'entity_rollup_audit': {'entity_key': key, 'parent_table': parent_name, 'parent_key_unique': True,
                                     'input_parents': len(parent), 'selected_parents': len(selected), 'returned_parents': len(rows),
                                     'join': 'left after per-child aggregation', 'filters': p.get('filters', []),
                                     'children': child_audits}}
    if derived:
        label = derived['label']
        columns.append(label)
        units.update({operand['label']: operand['unit'] for operand in derived['operands']})
        units[label] = derived['unit']
        result['entity_rollup_audit']['derived'] = {**derived, 'undefined_entities': _apply_derived(rows, derived)}
        provenance[label] = {'operation': 'derived', 'role': 'measure', 'formula': derived}
    default_charts = [derived['label']] if derived else [child['label'] for child in p['children']]
    chart_options = [p['chart_measure']] if p.get('chart_measure') else default_charts
    y = next((label for label in chart_options if any(row[label] is not None for row in rows)), None)
    if y is not None:
        result['visualization_blueprint'] = {'chart_type': 'bar', 'x': key, 'y': y, 'title': f'{y} by {key}'}
    return result
