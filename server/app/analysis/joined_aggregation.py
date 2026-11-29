"""Resolve joined aggregate inputs and verify their contributing row identities."""

from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import dataclass
import hashlib
import json
import pandas as pd


class JoinedGrainError(ValueError):
    """A joined input repeats an observation at a required source grain."""


def preserve_source_series(values, *, index=None, keep_object=False):
    series = pd.Series(values, dtype=object, index=index)
    if keep_object:
        return series
    types = {type(value) for value in values if value is not None and value is not pd.NA}
    dtypes = {int: 'Int64', float: 'Float64', str: 'string', bool: 'boolean'}
    dtype = dtypes.get(next(iter(types))) if len(types) == 1 else 'string' if not types else None
    if dtype == 'Int64' and any(value < -(2**63) or value >= 2**63 for value in series.dropna()):
        return series
    return series.astype(dtype) if dtype else series


def read_join_frame(conn, query, *, preserve_objects=()):
    """Build nullable arrays without pandas' SQL reader inferring SQLite types."""
    from app.services.request_control import checkpoint

    cursor = conn.execute(query)
    names = [column[0] for column in cursor.description]
    data = {name: [] for name in names}
    while rows := cursor.fetchmany(2048):
        checkpoint()
        for name, values in zip(names, zip(*rows)):
            data[name].extend(values)
    columns = {}
    for name, values in data.items():
        checkpoint()
        # Start with object storage even for homogeneous columns. Constructing
        # from a Python list can round a nullable 64-bit integer via float.
        columns[name] = preserve_source_series(values,keep_object=name in preserve_objects)
    frame = pd.DataFrame(columns)
    frame.attrs['sqlite_join_values'] = True
    return frame


def column_references(table_id, table, column):
    return column, f'{table}.{column}', f'{table_id}.{column}'


def joined_projection(conn, tables, columns, schema, edges, quote):
    counts = Counter(column.casefold() for names in columns.values() for column in names)
    projection = []
    bindings = defaultdict(set)
    owners = {}
    origins = {}
    for table_id, table in tables.items():
        for column in columns[table_id]:
            qualified = f'{table_id}.{column}'
            label = column if counts[column.casefold()] == 1 else qualified
            if label.casefold() in owners:
                raise ValueError(f'Conflicting column names in the joined projection: {label!r}.')
            owners[label.casefold()] = (label, (table_id,))
            origins[table_id, column] = label
            projection.append(f'{quote(table)}.{quote(column)} AS {quote(label)}')
            for reference in column_references(table_id, table, column):
                bindings[reference].add(label)

    table_types = {row[1]: (row[2], row[4]) for row in conn.execute('PRAGMA main.table_list')}
    reserved = set(owners)
    row_keys = {}
    source_columns = {table_id: [] for table_id in tables}
    for index, (table_id, table) in enumerate(tables.items()):
        kind, without_rowid = table_types.get(table, (None, True))
        real_names = {row[1].casefold() for row in schema[table_id]}
        rowid = next((name for name in ('rowid', '_rowid_', 'oid') if name not in real_names), None)
        if kind == 'table' and not without_rowid and rowid:
            keys = [rowid]
        else:
            keys = [row[1] for row in sorted(schema[table_id], key=lambda row: row[5]) if row[5]]
        source_columns[table_id] = [
            f'{quote(table)}.{quote(column)} AS {quote(origins[table_id, column])}'
            for column in columns[table_id]
        ]
        labels = []
        for part, key in enumerate(keys):
            name = f'__join_row_{index}_{part}'
            while name.casefold() in reserved:
                name += '_'
            reserved.add(name.casefold())
            labels.append(name)
            # SQLite preserves key types. Pandas can round nullable integer keys
            # when it coerces them to floats, so keep their exact SQLite values.
            value = f'{quote(table)}.{quote(key)}'
            expression = (f"CASE WHEN typeof({value}) = 'text' THEN 'text:' || hex(CAST({value} AS BLOB)) "
                          f"WHEN {value} IS NOT NULL THEN quote({value}) END AS {quote(name)}")
            projection.append(expression)
            source_columns[table_id].append(expression)
        row_keys[table_id] = labels
    equivalence = defaultdict(list)
    for index, (left, left_col, right, right_col) in enumerate(edges):
        if left == right or left_col != right_col or len(bindings[left_col]) < 2:
            continue
        name = f'__join_equal_{index}'
        while name.casefold() in reserved:
            name += '_'
        reserved.add(name.casefold())
        lhs = f'{quote(tables[left])}.{quote(left_col)}'
        rhs = f'{quote(tables[right])}.{quote(right_col)}'
        # A declared FK equality can use affinity or a nonbinary collation.
        # Only values with the same storage type and exact value may share an alias.
        projection.append(f'(typeof({lhs}) = typeof({rhs}) AND '
                          f'({lhs} COLLATE BINARY) IS ({rhs} COLLATE BINARY)) AS {quote(name)}')
        equivalence[left_col].append((origins[left, left_col], origins[right, right_col], name))

    exact_origins = {label: origin for origin, label in origins.items()}
    return projection, dict(bindings), dict(owners.values()), row_keys, equivalence, exact_origins, source_columns


def restore_equivalent_keys(frame, bindings, owners, equivalence):
    """Expose a legacy bare name only for a connected class of exact join keys."""
    used_names = {name.casefold() for name in frame.columns}
    proof_columns = []
    for reference, edges in equivalence.items():
        candidates = bindings[reference]
        proof_columns.extend(proof for _, _, proof in edges)
        if reference.casefold() in used_names:
            continue
        neighbors = defaultdict(set)
        for left, right, proof in edges:
            if frame[proof].all():
                neighbors[left].add(right)
                neighbors[right].add(left)
        representative = min(candidates)
        reached = {representative}
        pending = [representative]
        while pending:
            adjacent = neighbors[pending.pop()] - reached
            reached.update(adjacent)
            pending.extend(adjacent)
        if reached != candidates:
            continue
        frame[reference] = frame[representative]
        bindings[reference] = {reference}
        owners[reference] = tuple(sorted({table for label in candidates for table in owners[label]}))
        used_names.add(reference.casefold())
    return frame.drop(columns=proof_columns)


def _resolve(bindings, reference):
    from app.analysis.operations import ContractError

    matches = bindings.get(reference, ())
    if len(matches) != 1:
        reason = 'ambiguous' if matches else 'unknown'
        raise ContractError('$.analysis_plan.parameters',
                            f'{reason} joined column {reference!r}. Use an exact table-qualified column.')
    return next(iter(matches))


def _bind_aggregation(parameters, bindings):
    from app.analysis.operations import validate

    def resolve(reference):
        return _resolve(bindings, reference)

    bound = deepcopy(parameters)
    groups = {name: resolve(name) for name in bound.get('group_by', [])}
    if groups:
        bound['group_by'] = list(groups.values())
    if bound.get('sort_by') in groups:
        bound['sort_by'] = groups[bound['sort_by']]
    if 'fill_missing' in bound:
        bound['fill_missing'] = {groups[name]: value for name, value in bound['fill_missing'].items()}
    for measure in bound['measures']:
        measure['column'] = resolve(measure['column'])
    for predicate in bound.get('filters', []):
        _bind_filter(predicate, resolve)

    def bind_group_expression(node):
        if node.get('column') in groups:
            node['column'] = groups[node['column']]
        for child in node.get('args', []):
            bind_group_expression(child)

    for derived in bound.get('derived_measures', []):
        bind_group_expression(derived['expression'])
    return validate('aggregation', bound)



def _bind_filter(predicate, resolve):
    predicate['column'] = resolve(predicate['column'])
    if 'value_column' in predicate:
        predicate['value_column'] = resolve(predicate['value_column'])


def _ids(frame, keys, *, keep_order=False):
    if not keys or frame[keys].isna().any().any():
        raise ValueError('Cannot establish exact source-row identities.')
    rows = list(frame[keys].itertuples(index=False, name=None))
    return rows if keep_order else set(rows)


def _digest(identities):
    digest = hashlib.sha256()
    for i, identity in enumerate(sorted(identities)):
        if i % 2048 == 0:
            from app.services.request_control import checkpoint

            checkpoint()
        digest.update(json.dumps(identity, separators=(',', ':')).encode() + b'\n')
    return digest.hexdigest()


@dataclass
class JoinedSnapshot:
    """Rows, live constraints and contributing identities from one read transaction."""
    frame: object
    source_frames: dict
    bindings: dict
    owners: dict
    row_keys: dict
    origins: dict
    relationships: list
    population: dict | None = None

    def bind(self, kind, parameters):
        if kind == 'aggregation':
            return _bind_aggregation(parameters, self.bindings)
        bound = deepcopy(parameters)

        def resolve(reference):
            return _resolve(self.bindings, reference)

        filters = 'eligibility_filters' if kind == 'comparison_summary' else 'filters'
        for predicate in bound.get(filters, []):
            _bind_filter(predicate, resolve)
        if kind == 'comparison_summary':
            for key in ('column', 'value_column'):
                bound[key] = resolve(bound[key])
            if bound.get('group_by'):
                bound['group_by'] = [resolve(name) for name in bound['group_by']]
        elif kind == 'calendar_aggregate':
            bound['date_column'] = resolve(bound['date_column'])

            def formula(node):
                if 'column' in node:
                    node['column'] = resolve(node['column'])
                for child in node.get('args', []):
                    formula(child)

            if bound['metric'].get('expression'):
                formula(bound['metric']['expression'])
        return bound

    def prove(self, kind, p):
        from app.analysis.calendar import evaluate
        from app.analysis.entity_comparison import expression_columns
        from app.analysis.filtering import filter_data, parse_dates
        from app.services.planned_analysis import UnsupportedOperation

        explicit = self.population or {}
        mode = explicit.get('mode', 'retain')
        grain = explicit.get('grain_table')
        filters = p.get('eligibility_filters' if kind == 'comparison_summary' else 'filters', [])
        scoped = filter_data(self.frame, filters)
        measures = {}
        if kind == 'aggregation':
            measures = {m['label']: (m['column'], set(self.owners[m['column']])) for m in p['measures']}
            relevant = set().union(*(tables for _, tables in measures.values()))
            analytical_columns = set(p.get('group_by', [])) | {column for column, _ in measures.values()}
        elif kind == 'comparison_summary':
            left, right = set(self.owners[p['column']]), set(self.owners[p['value_column']])
            relevant = left if left == right and len(left) == 1 else set(self.source_frames)
            analytical_columns = set(p.get('group_by', [])) | {p['column'], p['value_column']}
        elif kind == 'calendar_aggregate':
            if p.get('category_column'):
                raise UnsupportedOperation('Grouped calendar aggregation requires one source table without joins.')
            expression = p['metric'].get('expression')
            analytical_columns = {p['date_column']}
            if p['metric']['aggregation'] == 'sum':
                measure_columns = expression_columns(expression)
                analytical_columns.update(measure_columns)
                owners = {self.owners[column] for column in measure_columns}
                if not owners and grain:
                    relevant = {grain}
                elif len(owners) == 1 and len(next(iter(owners))) == 1:
                    relevant = set(next(iter(owners)))
                else:
                    raise UnsupportedOperation('A joined calendar sum requires a single proven source grain for its measure.')
            else:
                relevant = set(self.source_frames)

            def within_years(frame):
                if p['date_column'] not in frame:
                    return frame
                dates = parse_dates(frame[p['date_column']], p['date_column'])
                # A missing date remains eligible for proof. The calendar
                # contract will reject it if it reaches calculation.
                return frame.loc[dates.isna() | dates.dt.year.isin(p['years'])]

            scoped = within_years(scoped)
        else:
            raise UnsupportedOperation('This typed calculation does not support verified joined inputs.')

        for column in sorted(analytical_columns):
            if self.frame[column].dtype == object:
                raise UnsupportedOperation(
                    f'Joined grouping or calculation on {column!r} with mixed SQLite storage types '
                    'or binary values is unsupported. The result could lose value distinctions.')

        if grain:
            if grain not in self.source_frames:
                raise UnsupportedOperation('The declared grain table is not in the verified join.')
            if kind == 'calendar_aggregate' and p['metric']['aggregation'] == 'sum' and grain not in relevant:
                raise UnsupportedOperation('The declared grain differs from the calendar measure source.')
            if kind == 'aggregation':
                relevant.add(grain)
            elif kind == 'comparison_summary' and len(relevant) == 1 and grain not in relevant:
                raise UnsupportedOperation('The declared grain differs from the comparison operands’ source.')
            else:
                relevant = {grain}

        audits = {}
        participating = {}
        for table in sorted(relevant):
            raw = self.source_frames[table]
            local = [f for f in filters if f['column'] in raw and ('value_column' not in f or f['value_column'] in raw)]
            eligible = filter_data(raw, local)
            if kind == 'calendar_aggregate':
                eligible = within_years(eligible)
            keys = self.row_keys[table]
            eligible_rows = _ids(eligible, keys, keep_order=True)
            eligible_ids = set(eligible_rows)
            if len(eligible_ids) != len(eligible_rows):
                raise UnsupportedOperation('Cannot prove distinct eligible source rows.')
            structural = _ids(self.frame, keys)
            excluded = eligible_ids - structural
            actual_rows = _ids(scoped, keys, keep_order=True)
            actual_ids = set(actual_rows)
            if not actual_ids <= eligible_ids:
                raise UnsupportedOperation('Joined rows do not agree with source-local eligibility.')
            if len(actual_rows) != len(actual_ids):
                raise JoinedGrainError(
                    f'Join repeats contributing rows in {table}. Use a typed operation that preserves the source grain.')
            if excluded and mode != 'matched_only':
                raise UnsupportedOperation(
                    f'The join would drop {len(excluded):,} eligible source rows from {table}. '
                    'Select matched-only explicitly or use a supported operation that retains the required rows.')
            participating[table] = (eligible, actual_ids)
            audits[table] = {
                'eligible': len(eligible_ids), 'eligible_sha256': _digest(eligible_ids),
                'joined': len(actual_ids), 'joined_sha256': _digest(actual_ids),
                'unmatched': len(excluded), 'unmatched_sha256': _digest(excluded),
                'excluded_by_joined_filters': len((eligible_ids & structural) - actual_ids),
            }

        observations = {}
        for label, (column, tables) in measures.items():
            observations[label] = {}
            for table in sorted(tables):
                keys = self.row_keys[table]
                eligible, actual_ids = participating[table]
                expected = _ids(eligible.loc[eligible[column].notna()], keys) & actual_ids
                actual = _ids(scoped.loc[scoped[column].notna()], keys)
                if expected != actual:
                    raise UnsupportedOperation('The joined measure does not agree with its source observations.')
                observations[label][table] = {'count': len(actual), 'sha256': _digest(actual)}
        if kind == 'calendar_aggregate':
            metric = p['metric']
            usable = scoped
            if metric['aggregation'] == 'sum':
                values = evaluate(metric['expression'], scoped, allow_missing=True)
                if hasattr(values, 'notna'):
                    usable = scoped.loc[values.notna()]
            observations[metric['name']] = {}
            for table in sorted(relevant):
                keys = self.row_keys[table]
                eligible, actual_ids = participating[table]
                expected = actual_ids
                if metric['aggregation'] == 'sum':
                    amounts = evaluate(metric['expression'], eligible, allow_missing=True)
                    if hasattr(amounts, 'notna'):
                        expected = _ids(eligible.loc[amounts.notna()], keys) & actual_ids
                contributing = _ids(usable, keys)
                if expected != contributing:
                    raise UnsupportedOperation('Calendar contributors differ from the eligible source observations.')
                observations[metric['name']][table] = {'count': len(contributing), 'sha256': _digest(contributing)}
        if kind == 'comparison_summary':
            from app.analysis.filtering import column_comparison

            condition = {key: p[key] for key in ('column','operator','value_column','value_type','date_part') if key in p}

            def comparison_populations(data):
                left, right = data[p['column']], data[p['value_column']]
                if p.get('value_type') == 'date':
                    left, right = parse_dates(left, p['column']), parse_dates(right, p['value_column'])
                return {'comparable': data.loc[left.notna() & right.notna()],
                        'matched': data.loc[column_comparison(data, condition)]}

            for label, subset in comparison_populations(scoped).items():
                observations[label] = {}
                for table in sorted(relevant):
                    keys = self.row_keys[table]
                    eligible, actual_ids = participating[table]
                    contributing = _ids(subset, keys)
                    if p['column'] in eligible and p['value_column'] in eligible:
                        expected = _ids(comparison_populations(eligible)[label], keys) & actual_ids
                        if expected != contributing:
                            raise UnsupportedOperation('Comparison contributors differ from the eligible source observations.')
                    observations[label][table] = {'count': len(contributing), 'sha256': _digest(contributing)}
        return {'relationships': self.relationships, 'mode': mode, 'grain_table': grain, 'sources': audits,
                'measures': observations}
