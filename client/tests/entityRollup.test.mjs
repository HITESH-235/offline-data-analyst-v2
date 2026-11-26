import assert from 'node:assert/strict';
import test from 'node:test';
import { inspectResult, makeChart, rankRows } from '../src/components/dataset/charts/chartModel.js';
import { calculationDetailSteps } from '../src/components/chat/calculationMetadata.js';

const result = {
  analysis_kind: 'entity_rollup',
  columns: ['asset_id', 'Labor'],
  data: [{ asset_id: 101, Labor: 24 }, { asset_id: 102, Labor: null }, { asset_id: 103, Labor: 0 }],
  units: { Labor: 'EUR' },
  entity_rollup_audit: { entity_key: 'asset_id', children: [
    { label: 'Labor', unmatched_entities: 1, missing_amount_rows: 1 },
  ] },
};

test('verified numeric entity key labels bars and undefined sums are omitted rather than turned into zero', () => {
  const model = inspectResult(result, {}, '');
  assert.equal(model.aggregated, true);
  assert.deepEqual(model.choices.bar, [{ x: 'asset_id', y: 'Labor' }]);
  const chart = makeChart(model, 'bar', 'asset_id', 'Labor', rankRows(model.data, 'asset_id', 'Labor'));
  const [bars] = chart.traces;
  assert.deepEqual(bars.customdata.map((key, i) => [key, bars.x[i]]), [['101', 24], ['103', 0]]);
  assert.match(bars.hovertemplate, /EUR/);
  assert.equal(chart.omitted, 1);
});

test('saved calculation details use each child filter and missing-amount policy', () => {
  const child = { label: 'Labor', table: 'plant.sqlite::labor', column: 'amount', foreign_key: 'machine',
    filters: [{ column: 'decision', operator: '==', value: 'approved' }], no_match: 'zero', missing_amounts: 'ignore' };
  const parameters = { entity_key: 'asset_id', children: [child] };
  const [details] = calculationDetailSteps(null, { tables: [{ step_index: 0, result }],
    provenance: { steps: [{ tool: 'entity_rollup', parameters }] } });
  assert.match(details.formulas.join(' '), /approved/);
  assert.match(details.exclusions[0], /no matching rows → zero/);
  assert.match(details.exclusions[0], /all-null sums left undefined/);
  assert.match(details.exclusions[0], /Unmatched entities: 1/);
});
