import json
import sqlite3
from typing import List

from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile
from pydantic import ValidationError
from sqlalchemy.orm import Session
from app.storage.sqlite.session import get_db
from app.models.dataset import DBDataset, Dataset, DatasetPreview
from app.models.dataset_context import DatasetContext
from app.services.dataset_manager import DatasetManager
from app.services import dataset_context
from app.services.dataset_ingestion import UPLOAD_ID, import_sqlite
from app.services.project_service import ProjectService

router = APIRouter(prefix="/datasets", tags=["Datasets"])

@router.get("", response_model=List[Dataset])
@router.get("/catalog", response_model=List[Dataset])
def list_catalog_datasets():
    """
    Returns pre-loaded catalog datasets from the fixed datasets/ directory.
    """
    return DatasetManager.get_catalog_datasets()


def require_project(db, project_id):
    if not ProjectService.get_project(db, project_id):
        raise HTTPException(404, 'Project not found.')


def owned_upload(db, project_id, dataset_id):
    dataset = db.query(DBDataset).filter_by(id=dataset_id, project_id=project_id).first()
    if not dataset or not UPLOAD_ID.fullmatch(dataset.id):
        raise HTTPException(404, 'Project dataset not found.')
    return dataset


@router.post('/project/{project_id}', status_code=201)
def upload_dataset(project_id: str, file: UploadFile, db: Session = Depends(get_db)):
    require_project(db, project_id)
    try:
        return import_sqlite(db, project_id, file.filename, file.file)
    except ValueError as error:
        raise HTTPException(400, str(error)) from None


@router.get('/project/{project_id}', response_model=List[Dataset])
def list_project_datasets(project_id: str, db: Session = Depends(get_db)):
    require_project(db, project_id)
    with dataset_context.pin(db, project_id) as snapshot:
        return [source for table in snapshot.catalog()['tables']
                if (source := snapshot.source(table)) is not None] + DatasetManager.get_catalog_datasets()


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('Context JSON contains duplicate fields.')
    return result


@router.put('/project/{project_id}/{dataset_id}/context', status_code=201)
async def replace_context(project_id: str, dataset_id: str, request: Request,
                          db: Session = Depends(get_db)):
    require_project(db, project_id)
    dataset = owned_upload(db, project_id, dataset_id)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > dataset_context.MAX_DOCUMENT_BYTES:
            raise HTTPException(413, 'Dataset context exceeds 64 KiB.')
        body.extend(chunk)
    try:
        from app.analysis.json_numbers import loads
        document = DatasetContext.model_validate(loads(body, object_pairs_hook=_unique_fields))
        version = dataset_context.attach(db, dataset, document)
    except ValidationError as error:
        raise HTTPException(422, error.errors(include_url=False, include_context=False, include_input=False)) from None
    except (ValueError, sqlite3.Error, OSError) as error:
        raise HTTPException(400, str(error)) from None
    return {'dataset_id': dataset_id, 'version_id': version}


@router.get('/project/{project_id}/{dataset_id}/context')
def read_context(project_id: str, dataset_id: str, version_id: str | None = None,
                 db: Session = Depends(get_db)):
    require_project(db, project_id)
    owned_upload(db, project_id, dataset_id)
    version = dataset_context.version_for(db, dataset_id, version_id)
    if not version:
        raise HTTPException(404, 'Dataset context version not found.')
    return {'dataset_id': dataset_id, 'version_id': version.id, 'document': json.loads(version.document)}


@router.get('/project/{project_id}/databases')
def list_project_databases(project_id: str, db: Session = Depends(get_db)):
    """List project-owned SQLite uploads by stable ID, independent of filename."""
    require_project(db, project_id)
    uploads = (db.query(DBDataset).filter(DBDataset.project_id == project_id,
                DBDataset.id.like('upload-%')).order_by(DBDataset.created_at, DBDataset.id).all())
    result = []
    for upload in uploads:
        if not UPLOAD_ID.fullmatch(upload.id):
            continue
        active = dataset_context.version_for(db, upload.id)
        try:
            with dataset_context.sqlite_schema(upload.filepath) as (_, columns, _):
                tables = list(columns)
        except (OSError, sqlite3.Error, ValueError):
            # Keep the upload visible if its source later becomes unavailable;
            # chat and context validation provide the actionable failure.
            tables = []
        result.append({'id': upload.id, 'filename': upload.filename,
                       'context_version_id': active.id if active else None,
                       'tables': tables})
    return result


@router.get('/project/{project_id}/{dataset_id}/preview', response_model=DatasetPreview)
def preview_project_dataset(project_id: str, dataset_id: str, db: Session = Depends(get_db)):
    require_project(db, project_id)
    with dataset_context.pin(db, project_id) as snapshot:
        dataset = snapshot.source(dataset_id)
        if not dataset:
            raise HTTPException(404, 'Project dataset not found.')
        return DatasetManager.get_preview(dataset)

@router.get("/{dataset_id}/preview", response_model=DatasetPreview)
def get_dataset_preview(dataset_id: str, db: Session = Depends(get_db)):
    try:
        db_dataset = DatasetManager.get_dataset(db, dataset_id=dataset_id)
    except ValueError as error:
        raise HTTPException(status_code=400,detail=str(error)) from None
    if not db_dataset:
        raise HTTPException(status_code=404, detail="Dataset not found in catalog")
    try:
        return DatasetManager.get_preview(db_dataset)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read dataset: {e}")

@router.get("/{dataset_id}/profile")
def get_dataset_profile(dataset_id: str, db: Session = Depends(get_db)):
    from app.services.metadata_service import MetadataService
    profile = MetadataService.get_profile(dataset_id)
    if not profile:
        raise HTTPException(status_code=404, detail="Dataset profile not found in catalog cache")
    return profile
