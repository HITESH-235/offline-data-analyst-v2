# Dataset context v1

Context is a project-owned JSON document attached to a SQLite upload. The database upload and every accepted context revision receive separate server-generated IDs. The uploaded filename is a display label. Query plans continue to use concrete table IDs, including `<upload-id>::<table>`.

## Backend endpoints

All paths are under `/api/v1/datasets/project/{project_id}`.

| Method and path | Behavior |
| --- | --- |
| `POST /` (optional trailing slash handled by the router) | Multipart field `file`. Upload a standalone SQLite `.db` or `.sqlite` file in rollback-journal mode, up to 512 MiB. Returns the upload ID and qualified table IDs. |
| `GET /` | List selectable uploaded tables in this project alongside the shared read-only catalog. |
| `GET /{table_id}/preview` | Preview a concrete project-owned table. |
| `GET /databases` | List uploaded database IDs, filenames, table names, and active context revision IDs for dashboard management. |
| `PUT /{upload_id}/context` | Attach or replace the entire document, up to 64 KiB. Returns a new immutable version ID. |
| `GET /{upload_id}/context` | Read the active document, or supply `?version_id=...` to read an older revision. |

A failed replacement leaves the active revision intact. Successful replacements append a new row. Prior versions remain available for the life of the project. Explicit project deletion removes its uploads, context versions, and saved reports.

## Document structure

The root requires `"version": 1`. Other root fields are optional.

| Field | Value |
| --- | --- |
| `purpose` | Assertion describing the database's purpose. |
| `tables` | Map keyed by exact SQLite table name. A table may contain a `meaning` assertion, `grain: {meaning, keys}`, and a `columns` map keyed by exact column name. Column entries accept `meaning` and `unit` assertions. |
| `relationships` | Array of `{from_table, to_table, column_pairs, meaning}`. Each pair contains `from_column` and `to_column`. The pairs must match one complete declared foreign key in declaration order. |
| `metrics` | Map of `{table, definition, measure}` entries. `measure` is the existing typed aggregate measure with an exact source column. This version supports descriptive definitions of single-column aggregates. A document cannot authorize a conversion. |
| `terminology` | Map of terms to assertions. |
| `limitations`, `ambiguities` | Arrays of assertions. |

An assertion looks like `{"text":"Vertical distance from the reference point","basis":"documented"}`. Allowed bases are `documented`, `user_confirmed`, and `unconfirmed_inference`. The attaching client supplies the first two as provenance claims. Discovered facts come from SQLite independently and cannot be uploaded as assertions. An inference remains available for inspection, but never supplies executable units or definitions. Keys supplied for grain must match a declared unique key. This schema check does not prove population, completeness, or contribution. M1 performs its existing checks during execution.

## Request pin and saved results

A request reads the project's active versions together and combines them with the discovered SQLite schema and a copy of the legacy catalog metadata. Existing planner and unit consumers read the same captured catalog. The compatibility view exposes established column meanings and units. The full typed documents, including their provenance, are available through the request snapshot for a future semantic validator. Managed uploads use discovered schema for their planner profile and do not require statistical profiling. Regenerating a profile cannot change a context revision.

Completed reports preserve version IDs and reopen from saved evidence. A pending choice, scope confirmation, typed follow-up, or ranking rerun compares its stored evidence with the active versions before execution and again before publication. The check is conservative across the project's visible context. A changed or unprovable revision requires a fresh request. Older reports remain reopenable. Older pending actions and typed follow-ups without evidence need a fresh request. An older context-free ranking can still use the existing source fingerprint when it proves that the inputs and their metadata are unchanged. Legacy shared-catalog documentation is pinned by value for each request and fingerprinted for action freshness. The imported version store does not backfill legacy profile files.

The dashboard exposes the same workflow through its SQLite database cards: upload, attach or replace a context JSON file, inspect the active revision, and explicitly opt into database-scoped chat. That opt-in sends the selected upload ID as `database_id`; it does not reuse the table selected for browsing. The option remains a preview and is off by default. Other file formats and broader semantic coverage remain outside this workflow.
