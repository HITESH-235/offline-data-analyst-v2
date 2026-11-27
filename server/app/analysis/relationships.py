"""Resolve whole SQLite foreign-key constraints, never individual predicates."""
from collections import defaultdict
import sqlite3
from string import ascii_lowercase, ascii_uppercase


def quote(name):
    return '"' + name.replace('"', '""') + '"'


def verify_sqlite_foreign_keys(conn, child_tables):
    """Check parent index compatibility on an FK-enabled read snapshot."""
    for child in sorted(set(child_tables)):
        try:
            # Compile only. Unlike foreign_key_check, this does not check rows.
            conn.execute(f'EXPLAIN INSERT INTO {quote(child)} DEFAULT VALUES').fetchall()
        except sqlite3.OperationalError as error:
            raise ValueError(f'SQLite foreign key validation failed for {child!r}: {error}') from error


def primary_key(conn, table):
    rows = conn.execute(f'PRAGMA table_info({quote(table)})').fetchall()
    return tuple(row[1] for row in sorted(rows, key=lambda row: row[5]) if row[5])


def unique_key(conn, table, columns):
    def same(key):
        return len(key) == len(columns) and set(key) == set(columns)

    return same(primary_key(conn, table)) or any(
        unique and not partial and same(tuple(row[2] for row in conn.execute(f'PRAGMA index_info({quote(index)})')))
        for _, index, unique, _, partial in conn.execute(f'PRAGMA index_list({quote(table)})')
    )


def pairs(relationship):
    if 'column_pairs' in relationship:
        return tuple((part['from_column'], part['to_column']) for part in relationship['column_pairs'])
    return ((relationship['from_column'], relationship['to_column']),)


def flatten(relationship):
    return [
        {'from_table': relationship['from_table'], 'from_column': child,
         'to_table': relationship['to_table'], 'to_column': parent}
        for child, parent in pairs(relationship)
    ]


def discover(conn, tables):
    """Keep declaration order within each constraint and preserve duplicates."""
    fold_table = str.maketrans(ascii_uppercase, ascii_lowercase)

    def fold(name):
        return name.translate(fold_table)

    by_name = {fold(name): catalog_id for catalog_id, name in tables.items()}
    columns = {table: {fold(row[1]): row[1] for row in conn.execute(f'PRAGMA table_xinfo({quote(name)})')}
               for table, name in tables.items()}
    for child, name in tables.items():
        grouped = defaultdict(list)
        for fk in conn.execute(f'PRAGMA foreign_key_list({quote(name)})'):
            grouped[fk[0]].append(fk)
        for rows in grouped.values():
            rows.sort(key=lambda fk: fk[1])
            parent = by_name.get(fold(rows[0][2]))
            if not parent:
                continue
            target = tuple(row[4] for row in rows)
            if all(col is None for col in target):
                target = primary_key(conn, tables[parent])
            else:
                target = tuple(columns[parent].get(fold(col)) if col is not None else None for col in target)
            if len(target) != len(rows) or any(col is None for col in target) or not unique_key(conn, tables[parent], target):
                continue
            relationship = {'from_table': child, 'to_table': parent}
            bound = [{'from_column': columns[child].get(fold(row[3])), 'to_column': col}
                     for row, col in zip(rows, target)]
            if any(part['from_column'] is None for part in bound):
                continue
            if len(bound) == 1:
                relationship.update(bound[0])
            else:
                relationship['column_pairs'] = bound
            yield relationship


def _signature(key):
    return tuple(sorted(((key['from_table'], key['from_column']), (key['to_table'], key['to_column']))))


def select_relationships(tables, keys, declared):
    """One uniquely identified constraint per edge of a connected tree."""
    if len(set(tables)) != len(tables):
        raise ValueError('Join tables must be distinct.')
    requested = defaultdict(set)
    for key in keys:
        left, right = key['from_table'], key['to_table']
        if left == right or left not in tables or right not in tables:
            raise ValueError('Join keys must connect two distinct selected tables.')
        group = requested[frozenset((left, right))]
        signature = _signature(key)
        if signature in group:
            raise ValueError('Join column pairs must be distinct.')
        group.add(signature)

    resolved = []
    adjacent = defaultdict(set)
    for endpoints, specified in requested.items():
        matches = [edge for edge in declared if frozenset((edge['from_table'], edge['to_table'])) == endpoints
                   and {_signature(key) for key in flatten(edge)} == specified]
        if len(matches) != 1:
            raise ValueError('Join keys must identify one complete, unambiguous declared foreign key per pair of tables.')
        edge, = matches
        resolved.append(edge)
        left, right = endpoints
        adjacent[left].add(right)
        adjacent[right].add(left)

    reached, pending = set(), [tables[0]]
    while pending:
        node = pending.pop()
        if node not in reached:
            reached.add(node)
            pending.extend(adjacent[node] - reached)
    if reached != set(tables) or len(resolved) != len(tables) - 1:
        raise ValueError('Join relationships must form one connected path without cycles.')
    return resolved
