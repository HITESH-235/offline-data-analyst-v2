"""Resolve joined aggregate inputs and verify their contributing row identities."""

from collections import Counter, defaultdict
from copy import deepcopy


class JoinedGrainError(ValueError):
    def __init__(self, detail, *, combines_grains):
        super().__init__(detail)
        self.combines_grains = combines_grains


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
    for index, (table_id, table) in enumerate(tables.items()):
        kind, without_rowid = table_types.get(table, (None, True))
        real_names = {row[1].casefold() for row in schema[table_id]}
        rowid = next((name for name in ('rowid', '_rowid_', 'oid') if name not in real_names), None)
        if kind == 'table' and not without_rowid and rowid:
            keys = [rowid]
        else:
            keys = [row[1] for row in sorted(schema[table_id], key=lambda row: row[5]) if row[5]]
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
            projection.append(f'CASE WHEN {value} IS NOT NULL THEN quote({value}) END AS {quote(name)}')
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
    return projection, dict(bindings), dict(owners.values()), row_keys, equivalence, exact_origins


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


def bind_columns(parameters, frame):
    from app.analysis.operations import ContractError, validate

    bindings = frame.attrs['joined_aggregation']['bindings']

    def resolve(reference):
        matches = bindings.get(reference, ())
        if len(matches) != 1:
            reason = 'ambiguous' if matches else 'unknown'
            raise ContractError('$.analysis_plan.parameters',
                                f'{reason} joined column {reference!r}. Use an exact table-qualified column.')
        return next(iter(matches))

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
        predicate['column'] = resolve(predicate['column'])
        if 'value_column' in predicate:
            predicate['value_column'] = resolve(predicate['value_column'])

    def bind_group_expression(node):
        if node.get('column') in groups:
            node['column'] = groups[node['column']]
        for child in node.get('args', []):
            bind_group_expression(child)

    for derived in bound.get('derived_measures', []):
        bind_group_expression(derived['expression'])
    return validate('aggregation', bound)


def check_contributions(frame, measures):
    evidence = frame.attrs.get('joined_aggregation')
    if not evidence:
        return

    sensitive_columns = [column for column, operation in measures.items()
                         if operation in {'count', 'sum', 'mean'}]
    combines_grains = len({evidence['owners'][column] for column in sensitive_columns}) > 1
    for column in sensitive_columns:
        contributing = frame[column].notna()
        if not contributing.any():
            continue
        # A shared key used as a measure is safe only at each possible source grain.
        for table in evidence['owners'][column]:
            keys = evidence['row_keys'][table]
            if not keys:
                raise ValueError(f'Cannot establish source row identity for {column!r} in {table}.')
            identities = frame.loc[contributing, keys]
            if identities.isna().any().any():
                raise ValueError(f'Cannot establish source row identity for {column!r} in {table}.')
            if identities.duplicated().any():
                raise JoinedGrainError(
                    f'Join repeats contributing rows for {column!r} from {table}. '
                    'Use a source or join that preserves one contribution per source row.',
                    combines_grains=combines_grains)


def check_join_grain(frame, owners, row_keys, grain_columns):
    """Require a single proven measure grain, or preserve every participating grain."""
    from app.services.planned_analysis import UnsupportedOperation

    population = row_keys
    if grain_columns:
        resolved = {owners.get(col, ()) for col in grain_columns}
        if len(resolved) != 1 or len(next(iter(resolved))) != 1:
            raise UnsupportedOperation('The joined operation cannot establish one contributing source grain for its operands.')
        population = {table: row_keys[table] for table in next(iter(resolved))}
    for table, keys in population.items():
        if not keys or frame[keys].isna().any().any() or frame[keys].duplicated().any():
            raise UnsupportedOperation(f'The join cannot verify one contribution per source row in {table}. Use a typed aggregation with an explicit measure grain.')
