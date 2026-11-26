import test from 'node:test';
import assert from 'node:assert/strict';
import { isAnalysisSource } from '../src/context/catalogSelection.js';
const catalog=[{id:'records.csv'},{id:'values.json'},{id:'lab.sqlite::observations'},{id:'billing.db::invoices'},{id:'billing.db'}];
test('only an explicitly selected concrete catalog entry can initiate analysis',()=>{
 for(const id of [null,undefined,'','missing.csv','billing.db','lab.sqlite','billing.db::unknown'])assert.equal(isAnalysisSource(id,catalog),false,String(id));
 for(const id of ['records.csv','values.json','lab.sqlite::observations','billing.db::invoices'])assert.equal(isAnalysisSource(id,catalog),true,id);
});
test('catalog order, familiar names and unrelated selection do not supply defaults',()=>{
 assert.equal(isAnalysisSource(null,catalog.toReversed()),false);
 assert.equal(isAnalysisSource('northwind.db',catalog),false);
 assert.equal(isAnalysisSource('records.csv',[]),false);
 assert.equal(isAnalysisSource('lab.sqlite::observations',[{id:'lab.sqlite::observations'}]),true);
});

test('units come from result metadata, not the name of a measurement',async()=>{
 const { unitFor }=await import('../src/components/dataset/charts/chartModel.js');
 assert.equal(unitFor({units:{}},'quantity'),'quantity');
 assert.equal(unitFor({units:{quantity:'litres'}},'quantity'),'litres');
 assert.equal(unitFor({units:{amount_cents:'USD cents'}},'amount_cents'),'USD cents');
 assert.equal(unitFor({units:{}},'amount_cents'),'amount_cents');
});
