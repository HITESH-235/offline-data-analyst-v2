import test from 'node:test';
import assert from 'node:assert/strict';
import { chatRequestBody, clarificationReplyMatchesScope } from '../src/context/chatRequest.js';

test('database-scoped requests carry only the explicitly chosen stable upload id', () => {
  assert.deepEqual(chatRequestBody('project-a', 'sum distance', {
    databaseScopedMode: true,
    databaseScopeId: 'upload-11111111-1111-4111-8111-111111111111.sqlite',
    datasetId: 'upload-22222222-2222-4222-8222-222222222222.sqlite::unrelated_table',
  }), {
    project_id: 'project-a',
    database_id: 'upload-11111111-1111-4111-8111-111111111111.sqlite',
    message: 'sum distance',
  });
});

test('database opt-in never falls back to the table selected for browsing', () => {
  assert.throws(() => chatRequestBody('project-a', 'sum distance', {
    databaseScopedMode: true,
    databaseScopeId: null,
    datasetId: 'readings.csv',
  }), /Select an uploaded database/);
});

test('ordinary chat keeps its existing concrete-table request shape', () => {
  assert.deepEqual(chatRequestBody('project-a', 'sum distance', {
    databaseScopedMode: false,
    databaseScopeId: 'ignored-database-id',
    datasetId: 'thermal.sqlite::readings',
  }), {
    project_id: 'project-a',
    dataset_id: 'thermal.sqlite::readings',
    message: 'sum distance',
  });
});

test('a typed clarification reply carries its server id and original database scope', () => {
  assert.deepEqual(chatRequestBody('project-a', 'operating_balance', {
    databaseScopedMode: true,
    databaseScopeId: 'upload-11111111-1111-4111-8111-111111111111.sqlite',
    datasetId: null,
    clarificationId: 'clarification-123',
  }), {
    project_id: 'project-a',
    database_id: 'upload-11111111-1111-4111-8111-111111111111.sqlite',
    clarification_id: 'clarification-123',
    message: 'operating_balance',
  });
});

test('fresh questions omit clarification ids and reply scope changes invalidate the pending id', () => {
  const fresh = chatRequestBody('project-a', 'a new question', {
    databaseScopedMode: true,
    databaseScopeId: 'upload-a.sqlite',
    datasetId: 'ignored-table',
  });
  assert.equal('clarification_id' in fresh, false);

  const reply = { projectId: 'project-a', databaseId: 'upload-a.sqlite', clarificationId: 'clar-1' };
  const current = { projectId: 'project-a', databaseScopeId: 'upload-a.sqlite', databaseScopedMode: true, clarificationId: 'clar-1' };
  assert.equal(clarificationReplyMatchesScope(reply, current), true);
  assert.equal(clarificationReplyMatchesScope(reply, { ...current, databaseScopeId: 'upload-b.sqlite' }), false);
  assert.equal(clarificationReplyMatchesScope(reply, { ...current, projectId: 'project-b' }), false);
  assert.equal(clarificationReplyMatchesScope(reply, { ...current, databaseScopedMode: false }), false);
  assert.equal(clarificationReplyMatchesScope(reply, { ...current, clarificationId: 'clar-2' }), false);
});
