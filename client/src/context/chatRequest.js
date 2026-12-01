export function clarificationReplyMatchesScope(reply, { projectId, databaseScopeId, databaseScopedMode, clarificationId }) {
  return Boolean(reply && reply.projectId === projectId && reply.databaseId === databaseScopeId
    && reply.clarificationId === clarificationId && databaseScopedMode);
}

export function chatRequestBody(projectId, message, {
  databaseScopedMode, databaseScopeId, datasetId, clarificationId = null, tableScope = null,
}) {
  if (databaseScopedMode) {
    if (!databaseScopeId) throw new Error('Select an uploaded database before asking a question.');
    return {
      project_id: projectId,
      database_id: databaseScopeId,
      ...(clarificationId ? { clarification_id: clarificationId } : {}),
      ...(tableScope ? { table_scope: tableScope } : {}),
      message,
    };
  }
  if (!datasetId) throw new Error('Select a concrete table before asking a question.');
  return { project_id: projectId, dataset_id: datasetId, message };
}
