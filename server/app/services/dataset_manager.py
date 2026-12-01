"""
DatasetManager: Handles loading and validating dataset files from the catalog.
"""

import os
import pandas as pd
import logging
from datetime import datetime
from typing import Optional, List
from app.core.config import settings
from app.core.constants import ALLOWED_EXTENSIONS
from app.models.dataset import DBDataset

logger = logging.getLogger(__name__)


class DatasetManager:
    @staticmethod
    def get_dataset(db, dataset_id: str) -> Optional[DBDataset]:
        """
        Returns a DBDataset object for the given dataset_id (filename or db_file::table_name).
        """
        from app.services.dataset_context import current_snapshot
        from app.services.dataset_ingestion import UPLOAD_ID

        snapshot = current_snapshot()
        if UPLOAD_ID.fullmatch(dataset_id.split('::', 1)[0]):
            return snapshot.source(dataset_id) if snapshot else None

        parent_db = None
        table_name = None

        if "::" in dataset_id:
            parts = dataset_id.split("::", 1)
            parent_db = os.path.basename(parts[0])
            table_name = parts[1]
            db_filename = parent_db
        else:
            db_filename = os.path.basename(dataset_id)

        ext = db_filename.split(".")[-1].lower() if "." in db_filename else ""

        if ext not in ALLOWED_EXTENSIONS:
            logger.warning(f"Unsupported file format: .{ext}")
            return None

        if ext in {'db','sqlite'} and not table_name:
            raise ValueError('Select a concrete SQLite table using database::table; whole-database analysis is unsupported.')

        filepath = os.path.join(settings.DATASETS_DIR, db_filename)

        if not os.path.exists(filepath):
            logger.warning(f"Dataset file not found: {filepath}")
            return None

        display_filename = table_name if table_name else db_filename

        return DBDataset(
            id=dataset_id,
            project_id="catalog",
            filename=display_filename,
            filepath=filepath,
            file_size_bytes=os.path.getsize(filepath),
            row_count=0,
            parent_db=parent_db,
            table_name=table_name,
            created_at=datetime.utcnow(),
        )

    @staticmethod
    def get_catalog_datasets() -> List[DBDataset]:
        """
        Scans datasets/ directory. Expands .db / .sqlite files into selectable table datasets.
        """
        datasets_dir = settings.DATASETS_DIR
        catalog = []

        if not os.path.exists(datasets_dir):
            logger.warning(f"Datasets directory '{datasets_dir}' does not exist.")
            return catalog

        for filename in sorted(os.listdir(datasets_dir)):
            ext = filename.split(".")[-1].lower() if "." in filename else ""
            if ext in ALLOWED_EXTENSIONS:
                filepath = os.path.join(datasets_dir, filename)
                if ext in ["db", "sqlite"]:
                    try:
                        import sqlite3
                        conn = sqlite3.connect(filepath)
                        cursor = conn.cursor()
                        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%';")
                        tables = [r[0] for r in cursor.fetchall()]
                        for tbl in sorted(tables):
                            try:
                                count_res = cursor.execute(f"SELECT COUNT(*) FROM \"{tbl}\"").fetchone()
                                r_count = count_res[0] if count_res else 0
                            except Exception:
                                r_count = 0
                            catalog.append(DBDataset(
                                id=f"{filename}::{tbl}",
                                project_id="catalog",
                                filename=tbl,
                                filepath=filepath,
                                file_size_bytes=os.path.getsize(filepath),
                                row_count=r_count,
                                parent_db=filename,
                                table_name=tbl,
                                created_at=datetime.utcnow(),
                            ))
                        conn.close()
                    except Exception as err:
                        logger.error(f"Failed to scan tables in '{filename}': {err}")
                else:
                    catalog.append(DBDataset(
                        id=filename,
                        project_id="catalog",
                        filename=filename,
                        filepath=filepath,
                        file_size_bytes=os.path.getsize(filepath),
                        row_count=0,
                        parent_db=None,
                        table_name=None,
                        created_at=datetime.utcnow(),
                    ))

        return catalog

    @staticmethod
    def load_dataset_dataframe(db_dataset: DBDataset, nrows: Optional[int] = None) -> pd.DataFrame:
        """
        Loads dataset file or database table into a Pandas DataFrame.
        """
        filepath = db_dataset.filepath
        ext = filepath.split(".")[-1].lower()

        if "::" in db_dataset.id or db_dataset.table_name:
            table_name = db_dataset.table_name or db_dataset.id.split("::")[-1]
            import sqlite3
            from contextlib import closing
            from app.analysis.joined_aggregation import read_join_frame
            from app.analysis.relationships import quote
            conn = sqlite3.connect(filepath)
            query = f"SELECT * FROM {quote(table_name)}"
            if nrows:
                query += f" LIMIT {nrows}"
            with closing(conn):
                return read_join_frame(conn, query)

        if ext == "csv":
            from app.analysis.checked_numeric import read_numeric_csv
            return read_numeric_csv(filepath, nrows=nrows)
        elif ext in {"xlsx", "json"}:
            from app.analysis.joined_aggregation import preserve_source_series
            if ext == "xlsx":
                # The workbook reader supplies typed cell values and an empty
                # marker for blanks. Text cells must bypass pandas' NA tokens.
                df = pd.read_excel(filepath, nrows=nrows, dtype=object,
                                   keep_default_na=False, na_values=[""])
            else:
                import json
                from app.analysis.checked_numeric import parse_source_real
                with open(filepath, encoding='utf-8') as source:
                    df = pd.DataFrame(json.load(source, parse_float=parse_source_real,
                                               parse_constant=parse_source_real), dtype=object)

            def preserve_column(column):
                values = [None if pd.api.types.is_scalar(value) and pd.isna(value) else value for value in column]
                observed = [value for value in values if value is not None]
                if ext == "xlsx" and observed and all(isinstance(value, datetime) for value in observed):
                    return pd.to_datetime(column)
                return preserve_source_series(values, index=column.index)

            df = df.apply(preserve_column)
            df.attrs['exact_file_values'] = True
            return df.head(nrows) if nrows else df
        elif ext in ["db", "sqlite"]:
            raise ValueError('Select a concrete SQLite table using database::table; no default or first table is selected.')

        raise ValueError(f"Unsupported format: .{ext}")

    @staticmethod
    def load_joined_snapshot(table_ids, join_keys, population=None):
        """Materialize the join and its exact unjoined inputs from a read snapshot."""
        import sqlite3
        from contextlib import closing
        from app.analysis.entity_sources import catalog_database
        from app.analysis.joined_aggregation import JoinedSnapshot, joined_projection, read_join_frame, restore_equivalent_keys
        from app.analysis.relationships import discover, flatten, quote, select_relationships, verify_sqlite_foreign_keys
        from app.services.olist_import import APPLICATION_ID, validate_join_grain
        from app.services.request_control import RequestStopped, checkpoint

        def stop_query():
            try:
                checkpoint()
                return 0
            except RequestStopped:
                return 1

        path, tables = catalog_database(table_ids)
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as conn:
            conn.set_progress_handler(stop_query, 10000)
            conn.execute('PRAGMA foreign_keys=ON')
            conn.execute('BEGIN')
            conn.execute('SELECT name FROM sqlite_master').fetchall()
            if conn.execute('PRAGMA application_id').fetchone()[0] == APPLICATION_ID:
                validate_join_grain(tables.values())
            relationships = select_relationships(table_ids, join_keys, list(discover(conn, tables)))
            verify_sqlite_foreign_keys(conn, (tables[rel['from_table']] for rel in relationships))
            keys = [key for edge in relationships for key in flatten(edge)]
            edges = [(k['from_table'],k['from_column'],k['to_table'],k['to_column']) for k in keys]
            schema = {table_id: conn.execute(f'PRAGMA table_xinfo({quote(table)})').fetchall()
                      for table_id, table in tables.items()}
            columns = {table: [row[1] for row in info if row[6] != 1] for table, info in schema.items()}
            if any(lc not in columns[left] or rc not in columns[right] for left, lc, right, rc in edges):
                raise ValueError('A declared join key references a column absent from the live schema.')

            joined = {table_ids[0]}
            joins = []
            while joined != set(tables):
                edge = next(e for e in relationships if (e['from_table'] in joined) != (e['to_table'] in joined))
                left, right = edge['from_table'], edge['to_table']
                target = right if left in joined else left
                # SQLite foreign keys compare with the parent key's collation
                # and affinity. Unary + removes the child's column affinity
                # without converting its value, so the parent governs equality.
                predicates = [f"{quote(tables[right])}.{quote(k['to_column'])} = "
                              f"+{quote(tables[left])}.{quote(k['from_column'])}" for k in flatten(edge)]
                joins.append(f"JOIN {quote(tables[target])} ON " + " AND ".join(predicates))
                joined.add(target)

            projection, bindings, owners, row_keys, equivalence, origins, source_columns = joined_projection(
                conn, tables, columns, schema, edges, quote)
            raw = {}
            for table_id, table in tables.items():
                checkpoint()
                raw[table_id] = read_join_frame(conn, f"SELECT {', '.join(source_columns[table_id])} FROM {quote(table)}")
            checkpoint()
            # A join can remove every value of one storage class. Keep the
            # same filter semantics on the joined and source populations.
            preserve_objects = {column for source in raw.values()
                                for column, dtype in source.dtypes.items() if dtype == object}
            frame = read_join_frame(
                conn, f"SELECT {', '.join(projection)} FROM {quote(tables[table_ids[0]])} " + " ".join(joins),
                preserve_objects=preserve_objects)
            frame = restore_equivalent_keys(frame, bindings, owners, equivalence)
            for alias, owner in owners.items():
                if alias not in origins:
                    for table in owner:
                        raw[table][alias] = raw[table][f'{table}.{alias}']
            frame.attrs['joined_source'] = True
            return JoinedSnapshot(frame, raw, bindings, owners, row_keys, origins, relationships, population)

    @staticmethod
    def get_preview(db_dataset: DBDataset) -> dict:
        """
        Returns a preview of the dataset (first 100 rows).
        """
        df = DatasetManager.load_dataset_dataframe(db_dataset, nrows=100)
        return {
            "columns": list(df.columns),
            "data": df.astype(object).where(df.notna(),"").to_dict(orient="records"),
            "row_count": len(df),
        }
