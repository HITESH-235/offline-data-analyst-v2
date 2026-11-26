"""Shared source proofs for the bounded entity operations."""
from contextlib import closing
from numbers import Integral
from pathlib import Path
import sqlite3


def quote(name):
    return '"' + name.replace('"', '""') + '"'


def catalog_database(tables):
    from app.services.dataset_manager import DatasetManager
    datasets = {name: DatasetManager.get_dataset(None, name) for name in tables}
    if any(not dataset or not dataset.table_name for dataset in datasets.values()):
        raise ValueError('Entity calculations require concrete SQLite tables.')
    paths = {Path(dataset.filepath).resolve() for dataset in datasets.values()}
    if len(paths) != 1:
        raise ValueError('Entity calculations require tables in the same SQLite database.')
    return paths.pop(), {name: dataset.table_name for name, dataset in datasets.items()}


def verify_foreign_keys(tables, edges, *, unique_parent=False):
    path, names = catalog_database(tables)
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        for edge in edges:
            child = names[edge['from_table']]
            parent = names[edge['to_table']]
            fk, pk = edge['from_column'], edge['to_column']
            keys = db.execute('PRAGMA foreign_key_list(' + quote(child) + ')').fetchall()
            matches = [row for row in keys if row[2] == parent and row[3] == fk and row[4] == pk]
            if len(matches) != 1 or sum(row[0] == matches[0][0] for row in keys) != 1:
                raise ValueError(f'Expected one declared single-column foreign key from {child}.{fk} to {parent}.{pk}.')
            if unique_parent and not declared_unique(db, parent, pk):
                raise ValueError(f'Parent key {parent}.{pk} must have a declared single-column primary or unique key.')


def declared_unique(db, table, key):
    columns = db.execute('PRAGMA table_info(' + quote(table) + ')').fetchall()
    if [row[1] for row in columns if row[5]] == [key]:
        return True
    return any(
        unique and not partial
        and [row[2] for row in db.execute('PRAGMA index_info(' + quote(index) + ')')] == [key]
        for _, index, unique, _, partial in db.execute('PRAGMA index_list(' + quote(table) + ')')
    )


def key_family(series):
    values = series.dropna()
    if values.empty:
        return None
    if values.map(lambda value: isinstance(value, str)).all():
        return 'text'
    if values.map(lambda value: isinstance(value, Integral) and not isinstance(value, bool)).all():
        return 'integer'
    raise ValueError('Entity keys must be text or integer identifiers; key coercion is unsupported.')


def resolve_plan_sources(plan):
    """Resolve staged sources while retaining the independent sources of other outputs."""
    from app.analysis.entity_comparison import resolve_source as comparison_source
    from app.analysis.entity_rollup import resolve_source as rollup_source
    from app.analysis.operations import ContractError
    from app.services.metadata_service import MetadataService

    resolvers = {'entity_comparison': comparison_source, 'entity_rollup': rollup_source}
    staged = [(i, out) for i, out in enumerate(plan['outputs']) if out['kind'] in resolvers]
    if not staged:
        return
    catalog = MetadataService.get_catalog_index()
    inherited = []
    for i, out in staged:
        try:
            resolved = resolvers[out['kind']](out['parameters'], out.get('source') or plan['source'], catalog)
        except (ValueError, sqlite3.Error) as error:
            raise ContractError(f'$.analysis_plan.outputs[{i}].source', str(error)) from None
        if out.get('source'):
            out['source'] = resolved
        else:
            inherited.append((out, resolved))
    if len(inherited) == len(plan['outputs']) and all(src == inherited[0][1] for _, src in inherited):
        plan['source'] = inherited[0][1]
    else:
        for out, src in inherited:
            out['source'] = src
