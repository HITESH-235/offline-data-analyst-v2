import os
import json
import logging
import datetime
import duckdb
from typing import Optional, Any, Dict, List
from app.core.config import settings
from app.core.constants import ALLOWED_EXTENSIONS
from app.services.category_context import (
    MAX_CARDINALITY, PROFILE_TOP_LIMIT, category_type, profile_category_values,
)

logger = logging.getLogger(__name__)

class MetadataService:
    @staticmethod
    def request_catalog() -> Dict[str, Any]:
        from app.services.dataset_context import current_snapshot

        snapshot = current_snapshot()
        return snapshot.catalog() if snapshot else MetadataService.get_catalog_index()

    @staticmethod
    def request_profile(dataset_id: str) -> Optional[Dict[str, Any]]:
        from app.services.dataset_context import current_snapshot

        snapshot = current_snapshot()
        if snapshot is None:
            return MetadataService.get_profile(dataset_id)
        entry = snapshot.table_metadata(dataset_id)
        if snapshot.source(dataset_id) is not None:
            return entry
        profile = MetadataService.get_profile(dataset_id)
        # The statistical cache cannot override pinned documentation.
        if not profile:
            return None
        documented = entry.get('documented_semantics') or {}
        profile = {**profile}
        cached_documentation = profile.get('documented_semantics') or {}
        # A refreshed profile may have more restrictive privacy metadata.
        # Suppress its samples until profile and catalog agree on exclusions.
        if any(set(cached_documentation.get(field) or []) - set(documented.get(field) or [])
               for field in ('sensitive_columns', 'identifier_columns')):
            profile.pop('categorical_summary', None)
        profile['documented_semantics'] = documented
        return profile

    @staticmethod
    def _get_metadata_dir() -> str:
        meta_dir = os.path.join(settings.WORKSPACE_DIR, "catalog_metadata")
        os.makedirs(meta_dir, exist_ok=True)
        return meta_dir

    @staticmethod
    def _get_profile_path(dataset_id: str) -> str:
        safe_id = dataset_id.replace("::", "__").replace("/", "_").replace("\\", "_")
        return os.path.join(MetadataService._get_metadata_dir(), f"profile_{safe_id}.json")

    @staticmethod
    def _get_file_info(filepath: str) -> Dict[str, Any]:
        stat = os.stat(filepath)
        info = {
            "size_bytes": stat.st_size,
            "mtime": stat.st_mtime
        }
        if os.path.splitext(filepath)[1].lower() == ".xlsx":
            info["xlsx_cell_policy"] = 1
        return info

    @staticmethod
    def generate_profile(filepath: str, dataset_id: str) -> Dict[str, Any]:
        """
        Generates statistical profile using DuckDB's native SUMMARIZE and SQL queries.
        """
        filename = os.path.basename(filepath)
        ext = filename.split(".")[-1].lower() if "." in filename else ""
        file_info = MetadataService._get_file_info(filepath)
        
        con = duckdb.connect(database=":memory:")
        workbook = None
        object_columns = []
        registered_names = {}

        parent_db = None
        table_name = None

        if "::" in dataset_id:
            parts = dataset_id.split("::", 1)
            parent_db = parts[0]
            table_name = parts[1]
            display_name = table_name
        else:
            display_name = filename
        
        # Form DuckDB read expression based on file extension
        if ext == "csv":
            read_expr = f"read_csv_auto('{filepath}')"
        elif ext == "json":
            read_expr = f"read_json_auto('{filepath}')"
        elif ext == "xlsx":
            from app.models.dataset import DBDataset
            from app.services.dataset_manager import DatasetManager

            workbook = DatasetManager.load_dataset_dataframe(DBDataset(id=dataset_id, filepath=filepath))
            # DuckDB can infer a single storage type for an object column and
            # coerce its cells. Profile those columns from the loaded values.
            object_columns = list(workbook.select_dtypes(include='object').columns)
            homogeneous = workbook.drop(columns=object_columns)
            read_expr = None
            if len(homogeneous.columns):
                registered_names = {f'field_{i}': name for i, name in enumerate(homogeneous.columns)}
                con.register('profile_sheet', homogeneous.set_axis(list(registered_names), axis='columns'))
                read_expr = 'profile_sheet'
        elif ext in ["db", "sqlite"]:
            import sqlite3
            if not table_name:
                raise ValueError('SQLite profiling requires an explicit concrete table.')
            target_table=table_name

            try:
                con.execute("INSTALL sqlite; LOAD sqlite;")
                con.execute(f"ATTACH '{filepath}' AS sqlite_db (TYPE SQLITE);")
                read_expr = f"sqlite_db.\"{target_table}\""
            except Exception:
                import pandas as pd
                s_conn = sqlite3.connect(filepath)
                df_temp = pd.read_sql_query(f"SELECT * FROM \"{target_table}\"", s_conn)
                s_conn.close()
                con.register("temp_sqlite_tbl", df_temp)
                read_expr = "temp_sqlite_tbl"
        else:
            raise ValueError(f"Unsupported format '.{ext}' for profiling.")

        # 1. Total row count
        row_count = len(workbook) if workbook is not None else con.execute(f"SELECT COUNT(*) FROM {read_expr}").fetchone()[0]

        # 2. Run SUMMARIZE to get column statistics
        rows, col_names = [], []
        if read_expr is not None:
            rows = con.execute(f"SUMMARIZE SELECT * FROM {read_expr}").fetchall()
            col_names = [desc[0] for desc in con.description]
        
        columns = []
        dtypes_map = {}
        missing_values = {}
        unique_values = {}
        numeric_summary = {}
        categorical_summary = {}
        
        had_invalid_values = False

        for row in rows:
            row_dict = dict(zip(col_names, row))
            registered = str(row_dict.get("column_name"))
            col = registered_names.get(registered, registered)
            columns.append(col)
            
            col_type = str(row_dict.get("column_type", "")).upper()
            dtypes_map[col] = col_type
            
            # Missing count
            null_pct = row_dict.get("null_percentage")
            if null_pct is not None:
                try:
                    null_pct_float = float(null_pct)
                    missing_cnt = int(round((null_pct_float / 100.0) * row_count))
                except Exception:
                    missing_cnt = 0
            else:
                missing_cnt = 0
            missing_values[col] = missing_cnt

            # Unique count
            approx_unique = row_dict.get("approx_unique")
            uniques_cnt = int(approx_unique) if approx_unique is not None else 0
            unique_values[col] = uniques_cnt

            # Check if identifier-like (high cardinality: >90% unique)
            is_identifier_like = (row_count > 0) and ((uniques_cnt / float(row_count)) > 0.90)

            # Determine numeric vs categorical
            is_numeric_type = any(t in col_type for t in ["INT", "FLOAT", "DOUBLE", "DECIMAL", "NUMERIC", "BIGINT", "HUGEINT", "TINYINT", "SMALLINT", "REAL"])

            if is_numeric_type and not is_identifier_like:
                # Process numeric summary stats
                def parse_stat_val(val):
                    nonlocal had_invalid_values
                    if val is None:
                        return None
                    try:
                        f_val = float(val)
                        if f_val != f_val or f_val == float("inf") or f_val == float("-inf"): # NaN or Inf check
                            had_invalid_values = True
                            return None
                        return f_val
                    except (ValueError, TypeError):
                        had_invalid_values = True
                        return None

                mean_val = parse_stat_val(row_dict.get("avg"))
                std_val = parse_stat_val(row_dict.get("std"))
                min_val = parse_stat_val(row_dict.get("min"))
                max_val = parse_stat_val(row_dict.get("max"))
                q25_val = parse_stat_val(row_dict.get("q25"))
                q50_val = parse_stat_val(row_dict.get("q50"))
                q75_val = parse_stat_val(row_dict.get("q75"))

                numeric_summary[col] = {
                    "mean": mean_val,
                    "std": std_val,
                    "min": min_val,
                    "max": max_val,
                    "25%": q25_val,
                    "50%": q50_val,
                    "75%": q75_val,
                    "is_identifier_like": False
                }
            if not (is_numeric_type and not is_identifier_like) or (
                0 < uniques_cnt <= MAX_CARDINALITY and category_type(col_type) in {'integer', 'number'}
            ):
                # Reuse the existing frequency query for categorical summaries
                # and cache low-cardinality numeric values without stringifying.
                top_val = "N/A"
                top_freq = 0
                top_frequent_values = []
                observed_values = None
                
                try:
                    # Targeted Top-N query capped at 15
                    quoted = '"' + registered.replace('"', '""') + '"'
                    cat_query = (f"SELECT {quoted} AS val, COUNT(*) AS cnt FROM {read_expr} "
                                 f"WHERE {quoted} IS NOT NULL GROUP BY {quoted} ORDER BY cnt DESC, val "
                                 f"LIMIT {PROFILE_TOP_LIMIT}")
                    top_rows = con.execute(cat_query).fetchall()
                    
                    if top_rows:
                        top_val = str(top_rows[0][0])
                        top_freq = int(top_rows[0][1])
                        top_frequent_values = [{"value": str(r[0]), "frequency": int(r[1])} for r in top_rows]
                        if not is_identifier_like and len(top_rows) <= MAX_CARDINALITY:
                            observed_values = profile_category_values(top_rows)
                except Exception as cat_err:
                    logger.warning(f"Could not compute top values for column '{col}': {cat_err}")

                categorical_summary[col] = {
                    "top": top_val,
                    "frequency": top_freq,
                    "top_frequent_values": top_frequent_values,
                    "observed_values": observed_values,
                    "unique_values_count": uniques_cnt,
                    "is_identifier_like": is_identifier_like
                }

        if workbook is not None:
            columns = list(workbook.columns)
            for col in object_columns:
                present = workbook[col].dropna()
                kinds = {type(value) for value in present}
                dtypes_map[col] = next(iter(kinds)).__name__.upper() if len(kinds) == 1 else 'MIXED'
                missing_values[col] = row_count - len(present)
                unique_values[col] = len({(type(value), value) for value in present})

        con.close()

        profile = {
            "dataset_id": dataset_id,
            "filename": filename,
            "filepath": filepath,
            "row_count": row_count,
            "columns": columns,
            "data_types": dtypes_map,
            "missing_values": missing_values,
            "unique_values": unique_values,
            "numeric_summary": numeric_summary,
            "categorical_summary": categorical_summary,
            "had_invalid_values": had_invalid_values,
            "file_info": file_info,
            "generated_at": datetime.datetime.utcnow().isoformat()
        }
        return profile

    @staticmethod
    def get_profile(dataset_id: str) -> Optional[Dict[str, Any]]:
        """
        Reads cached profile JSON for dataset_id. Returns None if missing.
        Does NOT trigger profiling.
        """
        profile_path = MetadataService._get_profile_path(dataset_id)
        if os.path.exists(profile_path):
            try:
                with open(profile_path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception as e:
                logger.error(f"Failed to read cached profile '{profile_path}': {e}")

        return None

    @staticmethod
    def scan_and_profile_catalog() -> Dict[str, Any]:
        """
        Scans datasets catalog. Profiles missing or stale datasets/tables.
        """
        from app.services.dataset_manager import DatasetManager
        catalog_datasets = DatasetManager.get_catalog_datasets()
        
        newly_profiled = []
        skipped_unchanged = []
        re_profiled = []

        for db_dataset in catalog_datasets:
            dataset_id = db_dataset.id
            filepath = db_dataset.filepath
            
            profile_path = MetadataService._get_profile_path(dataset_id)
            current_file_info = MetadataService._get_file_info(filepath)
            
            # Check cache validity
            if os.path.exists(profile_path):
                try:
                    with open(profile_path, "r", encoding="utf-8") as f:
                        cached = json.load(f)
                    cached_file_info = cached.get("file_info", {})
                    
                    same_file = (cached_file_info.get("size_bytes") == current_file_info["size_bytes"] and
                                 cached_file_info.get("mtime") == current_file_info["mtime"])
                    xlsx_policy = current_file_info.get("xlsx_cell_policy")
                    same_policy = xlsx_policy is None or cached_file_info.get("xlsx_cell_policy") == xlsx_policy
                    if same_file and same_policy:
                        skipped_unchanged.append(dataset_id)
                        continue
                    else:
                        logger.info(f"Dataset '{dataset_id}' changed. Re-profiling...")
                        profile = MetadataService.generate_profile(filepath, dataset_id)
                        if same_file and "documented_semantics" in cached:
                            profile["documented_semantics"] = cached["documented_semantics"]
                        with open(profile_path, "w", encoding="utf-8") as f:
                            json.dump(profile, f, indent=4)
                        re_profiled.append(dataset_id)
                        continue
                except Exception as e:
                    logger.warning(f"Error reading cache for '{dataset_id}': {e}. Re-generating.")
            
            # Missing cache -> generate new profile
            logger.info(f"Generating profile for '{dataset_id}'...")
            profile = MetadataService.generate_profile(filepath, dataset_id)
            with open(profile_path, "w", encoding="utf-8") as f:
                json.dump(profile, f, indent=4)
            newly_profiled.append(dataset_id)

        logger.info(
            f"Catalog scan: {len(newly_profiled)} new, "
            f"{len(skipped_unchanged)} unchanged, "
            f"{len(re_profiled)} re-profiled"
        )

        # Generate compact catalog index with FK discovery
        MetadataService.generate_catalog_index()

        return {
            "newly_profiled": newly_profiled,
            "skipped": skipped_unchanged,
            "re_profiled": re_profiled,
        }

    @staticmethod
    def _get_catalog_index_path() -> str:
        return os.path.join(MetadataService._get_metadata_dir(), "catalog_index.json")

    @staticmethod
    def get_catalog_index() -> Dict[str, Any]:
        path = MetadataService._get_catalog_index_path()
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception as e:
                logger.error(f"Failed to read catalog index: {e}")
        return MetadataService.generate_catalog_index()

    @staticmethod
    def generate_catalog_index() -> Dict[str, Any]:
        """
        Builds a compact global index of all catalog tables and discovers foreign key relationships.
        """
        datasets_dir = settings.DATASETS_DIR
        tables_summary = {}
        relationships = []

        # 1. Discover SQLite Foreign Key relationships
        if os.path.exists(datasets_dir):
            for filename in sorted(os.listdir(datasets_dir)):
                ext = filename.split(".")[-1].lower() if "." in filename else ""
                if ext in ["db", "sqlite"]:
                    filepath = os.path.join(datasets_dir, filename)
                    try:
                        import sqlite3
                        from contextlib import closing
                        from pathlib import Path
                        from app.analysis.relationships import discover

                        with closing(sqlite3.connect(Path(filepath).resolve().as_uri() + '?mode=ro', uri=True)) as conn:
                            conn.execute('BEGIN')
                            tables = {f'{filename}::{name}': name for (name,) in conn.execute(
                                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
                            relationships.extend(discover(conn, tables))
                    except Exception as err:
                        logger.warning(f"Error scanning FKs for '{filename}': {err}")

        # 2. Build compact summary from cached profiles
        meta_dir = MetadataService._get_metadata_dir()
        if os.path.exists(meta_dir):
            for meta_file in sorted(os.listdir(meta_dir)):
                if meta_file.startswith("profile_") and meta_file.endswith(".json"):
                    try:
                        with open(os.path.join(meta_dir, meta_file), "r", encoding="utf-8") as f:
                            prof = json.load(f)
                        ds_id = prof.get("dataset_id")
                        if not ds_id:
                            continue

                        cols = prof.get("columns", [])
                        row_count = prof.get("row_count", 0)
                        parent_db = prof.get("parent_db")
                        table_name = prof.get("table_name") or prof.get("filename")

                        tables_summary[ds_id] = {
                            "table_id": ds_id,
                            "filename": prof.get("filename"),
                            "parent_db": parent_db,
                            "table_name": table_name,
                            "columns": cols,
                            "row_count": row_count,
                            "data_types": prof.get("data_types", {}),
                            "documented_semantics": prof.get("documented_semantics", {})
                        }
                    except Exception:
                        pass

        index_data = {
            "tables": tables_summary,
            "relationships": relationships,
            "generated_at": datetime.datetime.utcnow().isoformat()
        }

        path = MetadataService._get_catalog_index_path()
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(index_data, f, indent=4)
        except Exception as e:
            logger.error(f"Failed to save catalog index: {e}")

        return index_data

    @staticmethod
    def list_available_datasets() -> List[str]:
        """
        Returns list of dataset_ids currently profiled and available in catalog.
        """
        meta_dir = MetadataService._get_metadata_dir()
        dataset_ids = []
        if os.path.exists(meta_dir):
            for meta_file in sorted(os.listdir(meta_dir)):
                if meta_file.startswith("profile_") and meta_file.endswith(".json"):
                    try:
                        with open(os.path.join(meta_dir, meta_file), "r", encoding="utf-8") as f:
                            data = json.load(f)
                            ds_id = data.get("dataset_id")
                            if ds_id:
                                dataset_ids.append(ds_id)
                    except Exception:
                        pass
        return dataset_ids
