import test from 'node:test';
import assert from 'node:assert/strict';
import { chatRequestBody } from '../src/context/chatRequest.js';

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
