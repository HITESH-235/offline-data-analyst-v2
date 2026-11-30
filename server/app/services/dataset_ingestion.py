"""Project-owned SQLite imports, with live schema discovery on a read snapshot."""
from contextlib import closing, contextmanager
from pathlib import Path
import re
import shutil
import sqlite3
from uuid import uuid4

from sqlalchemy import update

from app.analysis.relationships import discover, quote
from app.models.dataset import DBDataset
from app.models.project import DBProject
from app.utils.workspace import get_project_dir

MAX_DATASET_BYTES = 512 * 1024 * 1024
UPLOAD_SUFFIXES = {'.db', '.sqlite'}
UPLOAD_ID = re.compile(r'upload-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\.sqlite')


@contextmanager
def sqlite_schema(path):
    with closing(sqlite3.connect(Path(path).resolve(strict=True).as_uri() + '?mode=ro', uri=True)) as conn:
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('BEGIN')
        names = sorted(name for schema, name, kind, *_ in conn.execute('PRAGMA table_list')
                       if schema == 'main' and kind == 'table' and not name.startswith('sqlite_'))
        columns = {name: {row[1]: row[2] or 'unknown' for row in conn.execute(f'PRAGMA table_xinfo({quote(name)})')
                          if row[6] != 1} for name in names}
        if not columns:
            raise ValueError('The SQLite upload contains no supported tables.')
        yield conn, columns, list(discover(conn, {name: name for name in names}))


def import_sqlite(db, project_id, filename, stream):
    filename = Path(filename or '').name
    if Path(filename).suffix.lower() not in UPLOAD_SUFFIXES:
        raise ValueError('Upload a standalone SQLite .db or .sqlite file.')
    dataset_id = f'upload-{uuid4()}.sqlite'
    # A server-owned path and identity avoid collisions with another upload or the shared catalog.
    directory = Path(get_project_dir(project_id)) / 'data' / dataset_id
    directory.mkdir(parents=True)
    path = directory / 'source.sqlite'
    try:
        size = 0
        with path.open('xb') as destination:
            while block := stream.read(1024 * 1024):
                size += len(block)
                if size > MAX_DATASET_BYTES:
                    raise ValueError('The SQLite upload exceeds 512 MiB.')
                destination.write(block)
        with path.open('rb') as source:
            header = source.read(100)
        if not header.startswith(b'SQLite format 3\x00') or header[18:20] != b'\x01\x01':
            raise ValueError('Upload a standalone SQLite file checkpointed in rollback-journal mode.')
        with sqlite_schema(path) as (_, columns, _):
            tables = [f'{dataset_id}::{name}' for name in columns]
        owned = db.execute(update(DBProject).where(DBProject.id == project_id).values(id=DBProject.id))
        if owned.rowcount != 1:
            raise ValueError('Project no longer exists.')
        db.add(DBDataset(id=dataset_id, project_id=project_id, filename=filename,
                         filepath=str(path), file_size_bytes=size, row_count=0))
        db.commit()
    except (OSError, sqlite3.Error, ValueError) as error:
        db.rollback()
        shutil.rmtree(directory)
        raise ValueError(f'Could not import SQLite dataset: {error}') from error
    except Exception:
        db.rollback()
        shutil.rmtree(directory)
        raise
    return {'id': dataset_id, 'filename': filename, 'tables': tables}
