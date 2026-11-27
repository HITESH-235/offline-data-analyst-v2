import test from 'node:test';
import assert from 'node:assert/strict';
import {calculationOutputs, calculationSources, chartsForOutput} from '../src/components/dataset/analysisPackage.js';
import {inspectResult, makeChart, rankRows} from '../src/components/dataset/charts/chartModel.js';
const result={analysis_kind:'aggregation',columns:['Region','Order Count'],data:[{Region:'North','Order Count':3},{Region:'South','Order Count':1}],measure_provenance:{'Order Count':{operation:'count',source_column:'order_id'}}};
const pack={status:'complete',tables:[{id:'counts',result,source:{tables:['olist.db::orders']}},{id:'payments',result,source:{tables:['olist.db::order_payments']}}],charts:[{id:'bar',kind:'result',table_id:'counts',specification:{chart_type:'bar'}},{id:'other',kind:'result',table_id:'counts',specification:{chart_type:'scatter'}},{id:'png',kind:'artifact',table_id:'counts'}]};
test('package outputs and sources survive snapshot serialization independently of browsed table',()=>{
 const snapshot=JSON.parse(JSON.stringify({analysisPackage:pack,result:{columns:['raw'],data:[]},datasetId:'olist.db::customers'}));
 assert.deepEqual(calculationOutputs(snapshot),pack.tables);
 assert.deepEqual(calculationSources(snapshot.analysisPackage),['olist.db::orders','olist.db::order_payments']);
 assert.equal(snapshot.datasetId,'olist.db::customers');
 assert.deepEqual(chartsForOutput(pack,'counts').map(c=>c.id),['bar','other']);
});
test('failed package does not fall back to unrelated legacy rows',()=>{
 assert.deepEqual(calculationOutputs({analysisPackage:{status:'failed',tables:[]},result}),[]);
 assert.equal(calculationOutputs({result})[0].result,result);
});
test('charts use calculated measure counts and full result rows',()=>{
 const model=inspectResult(pack.tables[0].result);
 assert.equal(model.preferred,'bar');
 const ranked=rankRows(model.data,'Region','Order Count');
 const chart=makeChart(model,'bar','Region','Order Count',ranked,10);
 assert.deepEqual(chart.traces[0].x,[3,1]);
 assert.deepEqual(result.data,[{Region:'North','Order Count':3},{Region:'South','Order Count':1}]);
});

test('reopened grouped calendar chart reads all category pages directly from the table',()=>{
 const category = 'site', metric = 'Energy';
 const groups = ['A','B','C','D','E','F',null];
 const periods = ['2025-Q1','2025-Q2','2026-Q1'];
 const values = [[6,null,0],[2,9,null],[3,null,null],[4,8,null],[5,0,1],[null,12,3],[7,null,2]];
 const result = {
  analysis_kind:'calendar_aggregate', columns:['Quarter',category,metric],
  calendar_chart:{x:'Quarter',category,series:[metric],grain:'quarter'},
  units:{[metric]:'kWh'},
  data:periods.flatMap((period,i)=>groups.map((group,j)=>({Quarter:period,[category]:group,[metric]:values[j][i]}))),
 };
 const reopened=JSON.parse(JSON.stringify({analysisPackage:{status:'complete',tables:[{id:'trend',result}]}}));
 const [table]=calculationOutputs(reopened);
 const model=inspectResult(table.result);
 assert.deepEqual(model.types,['line']);
 assert.deepEqual(model.ids,[]);
 assert.equal(model.aggregated,true);
 const first=makeChart(model,'line','Quarter',metric,[],10,0);
 const last=makeChart(model,'line','Quarter',metric,[],10,1);
 const traces=[...first.traces,...last.traces];
 assert.equal(first.traces.length,5);
 assert.deepEqual(traces.map(trace=>trace.name),['A','B','C','D','E','F','Missing category']);
 assert.deepEqual(traces.map(trace=>trace.y),values);
 assert.ok(traces.every(trace=>!trace.connectgaps && trace.hovertemplate.includes('kWh')));
 assert.ok(traces.every(trace=>trace.x.join()===periods.join()));
 assert.deepEqual(table.result,result);
 table.result.data.push(table.result.data[0]);
 assert.deepEqual(inspectResult(table.result).types,[]);
});
