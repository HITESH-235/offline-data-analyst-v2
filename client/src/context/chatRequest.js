export function chatRequestBody(projectId, message, { databaseScopedMode, databaseScopeId, datasetId }) {
  if (databaseScopedMode) {
    if (!databaseScopeId) throw new Error('Select an uploaded database before asking a question.');
    return { project_id: projectId, database_id: databaseScopeId, message };
  }
  if (!datasetId) throw new Error('Select a concrete table before asking a question.');
  return { project_id: projectId, dataset_id: datasetId, message };
}
