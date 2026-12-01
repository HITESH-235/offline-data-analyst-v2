import React, { useRef, useState } from "react";
import { useProject } from "../../context/ProjectContext";
import {
  Folder,
  Library,
  Plus,
  Trash2,
  Edit3,
  FileSpreadsheet,
  Database,
  ChevronDown,
  ChevronRight,
  Table as TableIcon,
} from "lucide-react";

export const Sidebar = ({ onOpenSaved, savedActive }) => {
  const {
    projects,
    activeProjectId,
    datasets,
    databases,
    activeDatasetId,
    createProject,
    renameProject,
    deleteProject,
    selectProject,
    selectDataset,
    uploadDatabase,
    replaceDatabaseContext,
  } = useProject();

  const [newProjectName, setNewProjectName] = useState("");
  const [isCreating, setIsCreating] = useState(false);
  const [collapsedDbs, setCollapsedDbs] = useState({});
  const [databaseError, setDatabaseError] = useState('');
  const [databaseBusy, setDatabaseBusy] = useState('');
  const databaseInput = useRef(null);
  const contextInputs = useRef(new Map());

  const submitDatabase = async (file) => {
    if (!file) return;
    setDatabaseError(''); setDatabaseBusy('upload');
    try { await uploadDatabase(file); }
    catch (error) { setDatabaseError(error.message); }
    finally { setDatabaseBusy(''); if (databaseInput.current) databaseInput.current.value = ''; }
  };

  const submitContext = async (database, file) => {
    if (!file) return;
    setDatabaseError(''); setDatabaseBusy(database.id);
    try { await replaceDatabaseContext(database.id, file); }
    catch (error) { setDatabaseError(`${database.filename}: ${error.message}`); }
    finally {
      setDatabaseBusy('');
      const input = contextInputs.current.get(database.id);
      if (input) input.value = '';
    }
  };

  const toggleDbCollapse = (dbName) => {
    setCollapsedDbs((prev) => ({
      ...prev,
      [dbName]: !prev[dbName],
    }));
  };

  const handleCreate = async (e) => {
    e.preventDefault();
    if (!newProjectName.trim()) return;
    await createProject(newProjectName.trim());
    setNewProjectName("");
    setIsCreating(false);
  };

  const handleRename = (id, currentName) => {
    const newName = prompt("Enter new project name:", currentName);
    if (newName && newName.trim() && newName !== currentName) {
      renameProject(id, newName.trim());
    }
  };

  // Organize datasets into standalone files and database groups
  const [query, setQuery] = useState("");
  const search = query.trim().toLowerCase();
  const standaloneDatasets = [];
  const dbGroups = {};

  datasets.forEach((ds) => {
    if (search && !ds.id.toLowerCase().includes(search) &&
        !ds.filename.toLowerCase().includes(search) &&
        !ds.parent_db?.toLowerCase().includes(search)) return;
    if (ds.parent_db) {
      if (!dbGroups[ds.parent_db]) {
        dbGroups[ds.parent_db] = [];
      }
      dbGroups[ds.parent_db].push(ds);
    } else {
      standaloneDatasets.push(ds);
    }
  });

  return (
    <aside className="left-panel">
      {/* Project Switcher section */}
      <div style={{ display: "flex", flexDirection: "column", gap: "10px" }}>
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
          <h3 style={{ fontSize: "14px", fontWeight: "600", textTransform: "uppercase", color: "var(--text-secondary)" }}>
            Projects
          </h3>
          <button className="btn btn-secondary" style={{ padding: "4px 8px" }} aria-label="New project" onClick={() => setIsCreating(!isCreating)}>
            <Plus size={16} />
          </button>
        </div>

        {isCreating && (
          <form onSubmit={handleCreate} style={{ display: "flex", gap: "6px" }}>
            <input
              type="text"
              className="input-text"
              placeholder="Project name..."
              value={newProjectName}
              onChange={(e) => setNewProjectName(e.target.value)}
              autoFocus
            />
            <button className="btn btn-primary" style={{ padding: "8px" }} type="submit">
              Go
            </button>
          </form>
        )}

        <div className="project-list">
          {projects.map((proj) => (
            <div key={proj.id} className="project-row">
              <button type="button" className="nav-item" title={proj.name} aria-current={activeProjectId === proj.id || undefined}
                onClick={() => selectProject(proj.id, proj.name)}>
                <Folder size={15} /><span>{proj.name}</span>
              </button>
              <div className="project-actions">
                <button
                  className="project-action"
                  aria-label={`Rename ${proj.name}`}
                  title={`Rename ${proj.name}`}
                  onClick={() => handleRename(proj.id, proj.name)}
                >
                  <Edit3 size={14} />
                </button>
                <button
                  className="project-action project-action-danger"
                  aria-label={`Delete project ${proj.name}`}
                  title={`Delete whole project: ${proj.name}`}
                  onClick={() => {
                    if (confirm(`Are you sure you want to delete project "${proj.name}"? This removes all associated data.`)) {
                      deleteProject(proj.id);
                    }
                  }}
                >
                  <Trash2 size={14} />
                </button>
              </div>
            </div>
          ))}
        </div>
      </div>

      <hr style={{ borderColor: "var(--border-color)" }} />

      <button type="button" className="nav-item library-nav" aria-current={savedActive || undefined} onClick={onOpenSaved}>
        <Library size={17} /><span>Saved Analyses</span><ChevronRight size={14} />
      </button>

      <section aria-label="Datasets">
        <h3 className="nav-heading">Datasets</h3>
        <div className="database-library">
          <div className="database-library-heading">
            <span>SQLite databases</span>
            <button type="button" className="btn btn-secondary" disabled={!activeProjectId || databaseBusy === 'upload'}
              onClick={() => databaseInput.current?.click()}>
              {databaseBusy === 'upload' ? 'Uploading…' : 'Upload'}
            </button>
            <input ref={databaseInput} type="file" accept=".db,.sqlite,application/vnd.sqlite3,application/x-sqlite3"
              aria-label="Upload SQLite database" hidden onChange={event => submitDatabase(event.target.files?.[0])} />
          </div>
          {!databases.length && <p className="database-empty">No project SQLite databases yet.</p>}
          <ul className="database-list">
            {databases.map(database => (
              <li key={database.id} className="database-card">
                <div className="database-title" title={`${database.filename} · ${database.id}`}>
                  <Database size={14} aria-hidden="true" />
                  <span>{database.filename}</span>
                </div>
                <code className="database-id" title={database.id}>{database.id}</code>
                <p className="database-context-state" data-active={Boolean(database.context_version_id)}>
                  {database.context_version_id
                    ? <>Context active · <code title={database.context_version_id}>{database.context_version_id.slice(0, 8)}</code></>
                    : 'No active context'}
                </p>
                <p className="database-table-list" title={database.tables.join(', ')}>
                  {database.tables.length ? `${database.tables.length} table${database.tables.length === 1 ? '' : 's'} · ${database.tables.join(', ')}` : 'Tables unavailable'}
                </p>
                <button type="button" className="btn btn-secondary database-context-button"
                  disabled={!activeProjectId || databaseBusy === database.id}
                  onClick={() => contextInputs.current.get(database.id)?.click()}>
                  {databaseBusy === database.id ? 'Validating…' : database.context_version_id ? 'Replace context' : 'Attach context'}
                </button>
                <input type="file" accept=".json,application/json" hidden
                  aria-label={`${database.context_version_id ? 'Replace' : 'Attach'} context for ${database.filename}`}
                  ref={element => { if (element) contextInputs.current.set(database.id, element); else contextInputs.current.delete(database.id); }}
                  onChange={event => submitContext(database, event.target.files?.[0])} />
              </li>
            ))}
          </ul>
          {databaseError && <p className="database-error" role="alert">{databaseError}</p>}
        </div>
        <input className="input-text dataset-search" type="search" aria-label="Search datasets"
          placeholder="Search datasets" value={query} onChange={(event) => setQuery(event.target.value)} />
        <ul className="dataset-tree">
          {standaloneDatasets.map((dataset) => (
            <li key={dataset.id}>
              <button type="button" className="nav-item" aria-current={activeDatasetId === dataset.id || undefined}
                onClick={() => selectDataset(dataset.id)}>
                <FileSpreadsheet size={15} /><span>{dataset.filename}</span>
              </button>
            </li>
          ))}
          {Object.entries(dbGroups).map(([database, tables]) => {
            const expanded = Boolean(search) || !collapsedDbs[database];
            return (
              <li key={database}>
                <div className="dataset-branch">
                  {!search && (
                    <button type="button" className="nav-item tree-toggle" aria-expanded={expanded}
                      aria-label={`${expanded ? "Collapse" : "Expand"} ${database}`}
                      onClick={() => toggleDbCollapse(database)}>
                      {expanded ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
                    </button>
                  )}
                  <button type="button" className="nav-item" aria-expanded={expanded}
                    title="Expand this database and select a table to analyze"
                    onClick={() => toggleDbCollapse(database)}>
                    <Database size={15} /><span>{database}</span>
                  </button>
                </div>
                {expanded && (
                  <ul className="dataset-tree dataset-children">
                    {tables.map((dataset) => (
                      <li key={dataset.id}>
                        <button type="button" className="nav-item" aria-current={activeDatasetId === dataset.id || undefined}
                          onClick={() => selectDataset(dataset.id)}>
                          <TableIcon size={14} /><span>{dataset.filename}</span>
                        </button>
                      </li>
                    ))}
                  </ul>
                )}
              </li>
            );
          })}
          {!standaloneDatasets.length && !Object.keys(dbGroups).length && (
            <li className="nav-empty">{search ? "No matching datasets" : "No datasets in the catalog"}</li>
          )}
        </ul>
      </section>
    </aside>
  );
};
export default Sidebar;
