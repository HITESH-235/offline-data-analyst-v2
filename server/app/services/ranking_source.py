"""Conservative source versions for replayable, saved SQL and flat-file rankings."""
import hashlib
import json
import os
from pathlib import Path
import stat

from app.services.dataset_manager import DatasetManager
from app.services.request_control import checkpoint


def is_ranking(kind, parameters):
    return kind == 'aggregation' and bool(
        parameters.get('group_by') and parameters.get('sort_by') and parameters.get('limit')
    )


def _identity(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _file_version(path, sqlite):
    suffixes = ('-wal', '-journal', '-shm') if sqlite else ()
    if any(Path(str(path) + suffix).exists() for suffix in suffixes):
        raise ValueError('Unstable SQLite source')
    with path.open('rb') as source:
        before = os.fstat(source.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise ValueError('Source is not a regular file')
        header = source.read(100)
        if sqlite and (not header.startswith(b'SQLite format 3\x00') or header[18:20] != b'\x01\x01'):
            raise ValueError('SQLite source is not in a verifiable rollback journal mode')
        digest = hashlib.sha256(header)
        while block := source.read(1024 * 1024):
            checkpoint()
            digest.update(block)
        identity = _identity(before)
        if identity != _identity(os.fstat(source.fileno())) or identity != _identity(path.stat()):
            raise ValueError('Source changed during fingerprinting')
    if any(Path(str(path) + suffix).exists() for suffix in suffixes):
        raise ValueError('SQLite source changed during fingerprinting')
    return {'identity': identity, 'sha256': digest.hexdigest()}


def source_version(source, catalog):
    """Return no evidence for inputs whose unchanged state cannot be established."""
    files = {}
    tables = {}
    try:
        for name in source['tables']:
            checkpoint()
            dataset = DatasetManager.get_dataset(None, name)
            if not dataset or name not in catalog:
                return None
            path = Path(dataset.filepath).resolve(strict=True)
            if path not in files:
                files[path] = _file_version(path, bool(dataset.table_name))
            metadata = catalog[name]
            tables[name] = {
                'file': str(path), 'table': dataset.table_name,
                **{key: metadata.get(key) for key in ('columns', 'data_types', 'documented_semantics')},
            }
        payload = {'tables': tables, 'files': {str(path): value for path, value in files.items()},
                   'join_keys': source.get('join_keys', [])}
        stamp = hashlib.sha256(json.dumps(payload, sort_keys=True, allow_nan=False).encode()).hexdigest()
        return {'version': 1, 'sha256': stamp}
    except (OSError, ValueError, TypeError, RuntimeError):
        return None
