// M4 dashboard path: real file inputs, upload/context routes, local planner,
// clarification actions, and saved-report navigation.
import assert from 'node:assert/strict';
import { mkdir, writeFile } from 'node:fs/promises';
import { resolve, join } from 'node:path';
import { setTimeout as wait } from 'node:timers/promises';

const [rootArg, cdp, api, d1db, d1context, p1db, p1context, choicesdb, choicescontext] = process.argv.slice(2);
const root = resolve(rootArg);
const [tab] = (await (await fetch(`${cdp}/json/list`)).json()).filter(item => item.type === 'page');
const socket = new WebSocket(tab.webSocketDebuggerUrl);
await new Promise((resolveOpen, reject) => {
  socket.addEventListener('open', resolveOpen, { once: true });
  socket.addEventListener('error', reject, { once: true });
});
let sequence = 0;
const pending = new Map();
socket.addEventListener('message', ({ data }) => {
  const message = JSON.parse(data);
  if (!message.id || !pending.has(message.id)) return;
  const { resolve: done, reject } = pending.get(message.id);
  pending.delete(message.id);
  if (message.error) reject(Error(message.error.message));
  else done(message.result);
});
function command(method, params = {}) {
  const id = ++sequence;
  return new Promise((resolveCommand, reject) => {
    pending.set(id, { resolve: resolveCommand, reject });
    socket.send(JSON.stringify({ id, method, params }));
  });
}
async function evaluate(expression) {
  const { result, exceptionDetails } = await command('Runtime.evaluate', { expression, returnByValue: true });
  if (exceptionDetails) throw Error(exceptionDetails.exception?.description || exceptionDetails.text);
  return result.value;
}
async function until(expression, timeout = 15000) {
  const end = performance.now() + timeout;
  do {
    const value = await evaluate(expression);
    if (value) return value;
    await wait(100);
  } while (performance.now() < end);
  throw Error(`Timed out waiting for ${expression}; page: ${String(await evaluate('document.body.innerText')).slice(-1600)}`);
}
async function setFile(selector, path) {
  const rootNode = await command('DOM.getDocument', { depth: 1 });
  const found = await command('DOM.querySelector', { nodeId: rootNode.root.nodeId, selector });
  assert.ok(found.nodeId, `Missing file input ${selector}`);
  await command('DOM.setFileInputFiles', { files: [resolve(path)], nodeId: found.nodeId });
}
async function apiGet(path) {
  const response = await fetch(`${api}${path}`);
  const body = await response.json();
  assert.equal(response.ok, true, JSON.stringify(body));
  return body;
}
async function uploadDatabaseViaUi(path, projectId, expectedCount) {
  await setFile('input[aria-label="Upload SQLite database"]', path);
  const end = performance.now() + 20000;
  while (performance.now() < end) {
    const rows = await apiGet(`/datasets/project/${encodeURIComponent(projectId)}/databases`);
    if (rows.length >= expectedCount) return rows;
    await wait(150);
  }
  throw Error(`UI upload did not produce database ${expectedCount}`);
}
async function contextInputSelector(databaseId) {
  const ids = await evaluate(`[...document.querySelectorAll('.database-card .database-id')].map(x=>x.innerText.trim())`);
  const index = ids.indexOf(databaseId);
  assert.notEqual(index, -1, `Database card ${databaseId} not rendered`);
  return `ul.database-list > li.database-card:nth-child(${index + 1}) input[type="file"]`;
}
async function attachContext(databaseId, path) {
  await setFile(await contextInputSelector(databaseId), path);
  const end = performance.now() + 20000;
  while (performance.now() < end) {
    const rows = await apiGet(`/datasets/project/${encodeURIComponent(projectId)}/databases`);
    const row = rows.find(item => item.id === databaseId);
    if (row?.context_version_id) return row;
    await wait(150);
  }
  throw Error(`Context did not attach to ${databaseId}`);
}
async function selectDatabase(databaseId) {
  await evaluate(`(() => { const s=document.querySelector('#database-chat-select'); if(!s) throw Error('database scope selector missing'); const o=[...s.options].find(x=>x.value===${JSON.stringify(databaseId)}); if(!o) throw Error('database option missing'); s.value=o.value; s.dispatchEvent(new Event('change',{bubbles:true})); })()`);
  await until(`document.querySelector('#database-chat-select')?.value === ${JSON.stringify(databaseId)}`);
}
async function waitForSettledTurn(before, waitMs) {
  return until(`(()=>{const xs=[...document.querySelectorAll('.chat-turn.analyst-turn')];if(xs.length<=${before})return false;const t=xs.at(-1).innerText;return t&&!/Connecting to the analyst|Planning the analysis|Validating|Executing|Publishing|Saving the answer|Calculating|Verifying|Working database/i.test(t)})()`, waitMs);
}
async function sendQuestion(question, waitMs = 145000) {
  const before = await evaluate(`document.querySelectorAll('.chat-turn.analyst-turn').length`);
  await evaluate(`(() => { const e=document.querySelector('textarea[aria-label="Question for the analyst"]'); const set=Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value').set; set.call(e,${JSON.stringify(question)}); e.dispatchEvent(new Event('input',{bubbles:true})); })()`);
  await evaluate(`document.querySelector('button[aria-label="Send question"]').click()`);
  await waitForSettledTurn(before, waitMs);
  const msg = await evaluate(`(() => { const e=[...document.querySelectorAll('.chat-turn.analyst-turn')].at(-1); return {text:e?.innerText||'', hasResult:Boolean(e?.querySelector('.chat-result-card')), options:[...(e?.querySelector('[aria-label="Clarification choices"]')?.querySelectorAll('button')||[])].map(b=>({label:b.innerText.trim(),disabled:b.disabled}))}; })()`);
  outcomes.push({ question, elapsedMs: Math.round(await evaluate('performance.now()') - turnStart), ...msg });
  return msg;
}
async function clickClarification(preferred) {
  const buttons = await evaluate(`[...document.querySelectorAll('[aria-label="Clarification choices"] button')].map(b=>b.innerText.trim())`);
  assert.ok(buttons.length, 'Expected a pending clarification choice');
  const label = buttons.find(text => text === preferred) || buttons.find(text => /net amount/i.test(text)) ||
    buttons.find(text => /run|approve|continue/i.test(text)) || buttons[0];
  const before = await evaluate(`document.querySelectorAll('.chat-turn.analyst-turn').length`);
  const started = await evaluate('performance.now()');
  await evaluate(`[...document.querySelectorAll('[aria-label="Clarification choices"] button')].find(b=>b.innerText.trim()===${JSON.stringify(label)}).click()`);
  await waitForSettledTurn(before, 145000);
  const outcome = await evaluate(`(() => { const e=[...document.querySelectorAll('.chat-turn.analyst-turn')].at(-1); return {text:e?.innerText||'',hasResult:Boolean(e?.querySelector('.chat-result-card')),options:[...(e?.querySelector('[aria-label="Clarification choices"]')?.querySelectorAll('button')||[])].map(b=>b.innerText.trim())}; })()`);
  const clickMs = Math.round(await evaluate('performance.now()') - started);
  outcomes.push({ clarificationChoice: label, clickToResultMs: clickMs, ...outcome });
  return outcome;
}
const outcomes = [];
let projectId;
let turnStart = 0;
try {
  await command('Page.navigate', { url: 'http://127.0.0.1:18103/' });
  await until(`document.body.innerText.includes('Offline Data Analyst V2')`);
  let projects = [];
  const projectDeadline = performance.now() + 15000;
  while (!projects.length && performance.now() < projectDeadline) {
    projects = await apiGet('/projects/');
    if (!projects.length) await wait(100);
  }
  assert.ok(projects.length, 'Dashboard did not create its default project');
  projectId = projects[0].id;
  const databases = await apiGet(`/datasets/project/${encodeURIComponent(projectId)}/databases`);
  if (databases.length === 0) {
    const first = await uploadDatabaseViaUi(d1db, projectId, 1);
    await attachContext(first[0].id, d1context);
    const second = await uploadDatabaseViaUi(p1db, projectId, 2);
    await attachContext(second.find(item=>item.id!==first[0].id).id,p1context);
    const third = await uploadDatabaseViaUi(choicesdb, projectId, 3);
    await attachContext(third.find(item=>!first.some(a=>a.id===item.id) && !second.some(a=>a.id===item.id)).id,choicescontext);
  }
  const uploaded = await apiGet(`/datasets/project/${encodeURIComponent(projectId)}/databases`);
  assert.equal(uploaded.length,3);
  assert.equal(new Set(uploaded.map(item=>item.id)).size,3);
  assert.deepEqual(new Set(uploaded.map(item=>item.filename)),new Set(['observations.sqlite']));
  assert.ok(uploaded.every(item=>item.context_version_id));
  await evaluate(`document.querySelectorAll('button').length`);
  await evaluate(`[...document.querySelectorAll('button')].find(b=>b.innerText.trim()==='Chat').click()`);
  await until('Boolean(document.querySelector(".database-chat-toggle input"))');
  const initiallyChecked=await evaluate('document.querySelector(".database-chat-toggle input").checked');
  if (!initiallyChecked) { await evaluate('document.querySelector(".database-chat-toggle input").click()'); }
  await until('Boolean(document.querySelector("#database-chat-select"))');
    const dispatch = uploaded.find(item => item.tables.includes('receipts'));
  const production = uploaded.find(item => item.tables.includes('readings'));
  const choices = uploaded.find(item => item.tables.includes('invoices'));
  assert.ok(dispatch && production && choices);
  await selectDatabase(dispatch.id);
  turnStart = performance.now();
  const d1Result = await sendQuestion('Show yield by sector for 2025 with a chart.');
  if (d1Result.options.length) await clickClarification('Run this report');
  outcomes.push({ d1BrowserResultReady: d1Result.hasResult, d1Text: d1Result.text.slice(-500) });

  await selectDatabase(production.id);
  turnStart = performance.now();
  const p1Result = await sendQuestion('Show yield by region for 2025 with a chart.');
  if (p1Result.options.length) await clickClarification('Run this report');
  outcomes.push({ p1BrowserResultReady: p1Result.hasResult, p1Text: p1Result.text.slice(-500) });

  await selectDatabase(choices.id);
  turnStart = performance.now();
  const clarification = await sendQuestion('Show amount.');
  const labels = clarification.options.map(item=>item.label);
  outcomes.push({ clarificationLabels: labels });
  if (clarification.options.length) {
    // Reload restores the pending choice through chat history.
    const oldOrigin = await evaluate('performance.timeOrigin');
    await command('Page.reload',{});
    await until(`performance.timeOrigin !== ${oldOrigin} && document.readyState === 'complete'`);
    await evaluate(`[...document.querySelectorAll('button')].find(b=>b.innerText.trim()==='Chat').click()`);
    await until('Boolean(document.querySelector(".database-chat-toggle input"))');
    if (!await evaluate('document.querySelector(".database-chat-toggle input").checked'))
      await evaluate('document.querySelector(".database-chat-toggle input").click()');
    await until('Boolean(document.querySelector("#database-chat-select"))');
    await selectDatabase(choices.id);
    const restored = await until('Boolean(document.querySelector("[aria-label=\"Clarification choices\"]"))');
    void restored;
    await clickClarification('Net amount');
    outcomes.push({ choiceReloadRestored: true });
  }

  if (d1Result.hasResult) {
    await selectDatabase(dispatch.id);
    turnStart = performance.now();
    const follow = await sendQuestion('Show the same breakdown for 2024.');
    outcomes.push({ impliedFollowupOutcome: follow.text.slice(-800) });
  } else outcomes.push({ impliedFollowup: 'blocked: no successful baseline' });

  await selectDatabase(dispatch.id);
  turnStart = performance.now();
  const unsupported = await sendQuestion('Show weighted yield by sector.');
  outcomes.push({ unsupportedOutcome: unsupported.text.slice(-800) });

  const history = await apiGet(`/projects/${encodeURIComponent(projectId)}/analyses`);
  const beforeReload = history.map(item=>({id:item.id,question:item.question,result:item.result,analysisPackage:item.analysisPackage,datasetContext:item.datasetContext}));
  await evaluate(`[...document.querySelectorAll('button')].find(b=>b.innerText.trim()==='Saved Analyses').click()`);
  await until('document.querySelectorAll(".analysis-entry").length > 0',20000);
  const savedCount = await evaluate('document.querySelectorAll(".analysis-entry").length');
  outcomes.push({ savedAnalysesReopenedInDashboard: savedCount });
  const payload={projectId,uploaded:uploaded.map(row=>({id:row.id,filename:row.filename,context_version_id:row.context_version_id,tables:row.tables})),outcomes,saved:beforeReload};
  await mkdir(root,{recursive:true});
  await writeFile(join(root,'dashboard-live.json'),JSON.stringify(payload,null,2));
  console.log(JSON.stringify({projectId,uploads:payload.uploaded.map(({id,filename,context_version_id})=>({id,filename,context_version_id})),outcomes:outcomes.map(item=>Object.fromEntries(Object.entries(item).filter(([k])=>!['text'].includes(k))))},null,2));
} catch (error) {
  const payload={projectId,outcomes,error:String(error),stack:error?.stack,page:await evaluate('document.body.innerText').catch(()=>'<unavailable>')};
  await mkdir(root,{recursive:true});
  await writeFile(join(root,'dashboard-live-failure.json'),JSON.stringify(payload,null,2));
  console.error(JSON.stringify(payload,null,2));
  process.exitCode=1;
} finally { socket.close(); }
