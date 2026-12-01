import test from 'node:test';
import assert from 'node:assert/strict';
import { inspectResult, makeChart, rankRows } from '../src/components/dataset/charts/chartModel.js';

test('M4 reopened grouped output chart uses the verified table values and labels', () => {
  const savedResult = {
    columns: ['sector', 'Cleared yield'],
    data: [{ sector: 'North', 'Cleared yield': 120 }, { sector: 'South', 'Cleared yield': 75 }],
    units: { 'Cleared yield': 'EUR' },
  };
  const model = inspectResult(savedResult);
  const chart = makeChart(model, 'bar', 'sector', 'Cleared yield',
    rankRows(model.data, 'sector', 'Cleared yield'), 10);
  assert.deepEqual(chart.rows.map(row => [row.label, row.value]), [['North', 120], ['South', 75]]);
  assert.deepEqual(chart.traces[0].customdata, ['North', 'South']);
  assert.deepEqual(chart.traces[0].x, [120, 75]);
  assert.match(chart.traces[0].hovertemplate, /EUR/);
});
