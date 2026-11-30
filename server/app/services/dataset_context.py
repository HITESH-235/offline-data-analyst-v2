"""Capture one project-scoped documentation and catalog snapshot per request."""
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
import hashlib
import json
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import func, select, update

from app.analysis.relationships import pairs, unique_key, verify_sqlite_foreign_keys
from app.models.dataset import DBDataset
from app.models.dataset_context import DBContextVersion
from app.services.dataset_ingestion import UPLOAD_ID, sqlite_schema
from app.services.metadata_service import MetadataService
from app.services.request_control import checkpoint

MAX_DOCUMENT_BYTES = 64 * 1024


def _validate_document(document, conn, columns, relationships):
    def check(table, references=()):
        if table not in columns:
            raise ValueError(f'Unknown context table {table!r}.')
        unknown = set(references) - columns[table].keys()
        if unknown:
            raise ValueError(f'Unknown context columns in {table!r}: {sorted(unknown)!r}.')

    for table, spec in document.tables.items():
        keys = spec.grain.keys if spec.grain else ()
        check(table, [*spec.columns, *keys])
        if keys and (len(set(keys)) != len(keys) or not unique_key(conn, table, keys)):
            raise ValueError(f'Grain keys must name a complete declared unique key in {table!r}.')
    seen = set()
    for spec in document.relationships:
        child, parent = spec.from_table, spec.to_table
        signature = tuple((pair.from_column, pair.to_column) for pair in spec.column_pairs)
        check(child, [left for left, _ in signature])
        check(parent, [right for _, right in signature])
        key = (child, parent, signature)
        matches = [edge for edge in relationships if (edge['from_table'], edge['to_table'], pairs(edge)) == key]
        if child == parent or len(matches) != 1 or key in seen:
            raise ValueError('Context relationship must identify one complete, unambiguous declared foreign key in order.')
        verify_sqlite_foreign_keys(conn, [child])
        seen.add(key)
    for spec in document.metrics.values():
        measure = spec.measure
        references = [name for predicate in spec.required_filters
                      for name in (predicate.column, predicate.value_column) if name is not None]
        check(spec.table, [*(spec.required_grouping or []), *references, *([measure.column] if measure else [])])
        if (measure is None) == (spec.unsupported_operation is None):
            raise ValueError('Context metrics must define one typed measure or an unsupported operation.')
        if measure is None:
            continue
        column = document.tables.get(spec.table)
        details = column.columns.get(measure.column) if column else None
        unit = details.unit if details else None
        if measure.divide_by is not None or (measure.unit is not None and
                (measure.operation in {'count', 'count_distinct'} or not unit or not unit.established
                 or measure.unit != unit.text)):
            raise ValueError('Context metrics require source units and cannot authorize unit conversions.')


def attach(db, dataset, document):
    from app.analysis.operations import predicate_identity

    payload = document.model_dump(mode='json', exclude_none=True)
    for name, metric in document.metrics.items():
        if metric.required_filters:
            payload['metrics'][name]['required_filters'] = [
                predicate_identity(predicate.model_dump(exclude_unset=True)) for predicate in metric.required_filters]
    body = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
    if len(body.encode()) > MAX_DOCUMENT_BYTES:
        raise ValueError('Dataset context exceeds 64 KiB.')
    with sqlite_schema(dataset.filepath) as (conn, columns, relationships):
        _validate_document(document, conn, columns, relationships)
    # Serialize with project deletion before appending the new active revision.
    owned = db.execute(update(DBDataset).where(DBDataset.id == dataset.id,
                       DBDataset.project_id == dataset.project_id).values(id=DBDataset.id))
    if owned.rowcount != 1:
        raise ValueError('Project dataset no longer exists.')
    version = DBContextVersion(id=str(uuid4()), dataset_id=dataset.id, document=body)
    db.add(version)
    db.commit()
    return version.id


def version_for(db, dataset_id, version=None):
    query = db.query(DBContextVersion).filter_by(dataset_id=dataset_id)
    if version is not None:
        query = query.filter_by(id=version)
    return query.order_by(DBContextVersion.sequence.desc()).first()


def _rows(db, project_id):
    latest = (select(func.max(DBContextVersion.sequence))
              .where(DBContextVersion.dataset_id == DBDataset.id).correlate(DBDataset).scalar_subquery())
    rows = (db.query(DBDataset, DBContextVersion.id, DBContextVersion.document)
            .outerjoin(DBContextVersion, DBContextVersion.sequence == latest)
            .filter(DBDataset.project_id == project_id, DBDataset.id.like('upload-%')).all())
    return [row for row in rows if UPLOAD_ID.fullmatch(row[0].id)]


def _legacy_stamp(catalog):
    documentation = {name: entry['documented_semantics'] for name, entry in catalog.get('tables', {}).items()
                     if entry.get('documented_semantics')}
    return (hashlib.sha256(json.dumps(documentation, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            if documentation else None)


def _semantics(table):
    """Only established claims can affect existing planner and unit-binding behavior."""
    return {
        key: values for key, values in {
            'units': {name: column.unit.text for name, column in table.columns.items()
                      if column.unit and column.unit.established},
            'definitions': {name: column.meaning.text for name, column in table.columns.items()
                            if column.meaning and column.meaning.established},
        }.items() if values
    }


@dataclass(frozen=True)
class DatasetContextSnapshot:
    _catalog: dict
    _sources: dict
    _documents: dict
    _evidence: dict

    def catalog(self):
        return deepcopy(self._catalog)

    def source(self, table_id):
        return self._sources.get(table_id)

    def table_metadata(self, table_id):
        return deepcopy(self._catalog['tables'].get(table_id, {}))

    def document(self, dataset_id):
        """Give future validators claims with basis intact, apart from discovered facts."""
        raw = self._documents.get(dataset_id)
        return json.loads(raw) if raw is not None else None

    def evidence(self):
        return deepcopy(self._evidence)


_active = ContextVar('dataset_context_snapshot', default=None)


def current_snapshot():
    return _active.get()


@contextmanager
def pin(db, project_id):
    from app.models.dataset_context import DatasetContext

    catalog = deepcopy(MetadataService.get_catalog_index())
    catalog.setdefault('tables', {})
    catalog.setdefault('relationships', [])
    evidence = {'version': 1, 'datasets': {}, 'legacy_documentation': _legacy_stamp(catalog)}
    sources, documents = {}, {}
    for dataset, version, raw in _rows(db, project_id) if project_id is not None else ():
        checkpoint()
        doc = DatasetContext.model_validate_json(raw) if raw else None
        with sqlite_schema(dataset.filepath) as (conn, columns, relationships):
            if doc is not None:
                _validate_document(doc, conn, columns, relationships)
        evidence['datasets'][dataset.id] = version
        if raw is not None:
            documents[dataset.id] = raw
        for table, fields in columns.items():
            name = f'{dataset.id}::{table}'
            spec = doc.tables.get(table) if doc else None
            entry = {'table_id': name, 'parent_db': dataset.id, 'table_name': table,
                     'filename': dataset.filename, 'columns': list(fields), 'data_types': fields,
                     'documented_semantics': _semantics(spec) if spec else {}}
            catalog['tables'][name] = entry
            sources[name] = DBDataset(id=name, project_id=project_id, filename=table,
                                      filepath=dataset.filepath, file_size_bytes=dataset.file_size_bytes,
                                      row_count=0, parent_db=dataset.id, table_name=table,
                                      created_at=dataset.created_at)
        for relationship in relationships:
            catalog['relationships'].append({
                **relationship, **{key: f'{dataset.id}::{relationship[key]}' for key in ('from_table', 'to_table')}
            })
    snapshot = DatasetContextSnapshot(catalog, sources, documents, evidence)
    token = _active.set(snapshot)
    try:
        yield snapshot
    finally:
        _active.reset(token)


def require_current(db, project_id, evidence, *, allow_context_free_legacy=False):
    """Revalidate stored actions conservatively against all visible documentation."""
    active = {'version': 1, 'datasets': {dataset.id: version for dataset, version, _
                                        in _rows(db, project_id)},
              'legacy_documentation': _legacy_stamp(MetadataService.get_catalog_index())}
    snapshot_evidence = current_snapshot().evidence()
    legacy = (evidence is None and allow_context_free_legacy
              and not active['datasets'] and not active['legacy_documentation'])
    if snapshot_evidence != active or (evidence != active and not legacy):
        raise HTTPException(409, 'Dataset context changed or is unavailable. Request a fresh analysis before running this saved action.')
