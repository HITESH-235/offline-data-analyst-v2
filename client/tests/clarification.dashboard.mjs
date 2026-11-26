import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { join } from "node:path";
import { setTimeout as wait } from "node:timers/promises";

const [root, dashboard, api, cdp] = process.argv.slice(2);
const cases = JSON.parse(await readFile(join(root, "expectations.json"), "utf8"));
const [tab] = (await (await fetch(`${cdp}/json/list`)).json()).filter(target => target.type === "page");
const socket = new WebSocket(tab.webSocketDebuggerUrl);
await new Promise((resolve, reject) => {
  socket.addEventListener("open", resolve, { once: true });
  socket.addEventListener("error", reject, { once: true });
});
let next = 0;
const pending = new Map();
socket.addEventListener("message", ({ data }) => {
  const message = JSON.parse(data);
  if (message.id && pending.has(message.id)) {
    const { resolve, reject } = pending.get(message.id);
    pending.delete(message.id);
    if (message.error) reject(Error(message.error.message));
    else resolve(message.result);
  }
});
function command(method, params) {
  const id = ++next;
  return new Promise((resolve, reject) => {
    pending.set(id, { resolve, reject });
    socket.send(JSON.stringify({ id, method, params }));
  });
}
async function evaluate(expression) {
  const { result, exceptionDetails } = await command("Runtime.evaluate", {
    expression, returnByValue: true,
  });
  if (exceptionDetails) throw Error(exceptionDetails.exception?.description ?? exceptionDetails.text);
  return result.value;
}
async function until(expression, ms = 15000) {
  const end = performance.now() + ms;
  do {
    let result;
    try { result = await evaluate(expression); } catch (error) {
      if (!/context|navigat/i.test(error.message)) throw error;
    }
    if (result) return result;
    await wait(30);
  } while (performance.now() < end);
  throw Error(`Dashboard did not reach ${expression}\n${await evaluate("document.body.innerText")}`);
}
const buttons = (name, scope = "document") =>
  `[...${scope}.querySelectorAll('button')].find(b => b.innerText.trim() === ${JSON.stringify(name)} && !b.disabled)`;
const choices = 'document.querySelector("[aria-label=\'Clarification choices\']")';
async function click(selector) {
  await until(`Boolean(${selector})`);
  await evaluate(`${selector}.click()`);
}
async function reload() {
  const origin = await evaluate("performance.timeOrigin");
  await command("Page.reload", {});
  await until(`performance.timeOrigin !== ${origin} && document.readyState === 'complete'`);
}
function byGroup(rows) {
  return rows.sort(([left], [right]) => left.localeCompare(right));
}
async function checkReport(test) {
  const table = await until(`document.querySelector('.result-workspace tbody tr') &&
    [...document.querySelectorAll('.result-workspace tbody tr')]
      .map(row => [...row.cells].map(cell => cell.innerText))`);
  const header = test.label.includes(test.unit) ? test.label : `${test.label} (${test.unit})`;
  assert.equal(await evaluate('document.querySelector(".result-workspace th:last-child").innerText.trim()'), header);
  assert.deepEqual(byGroup(table.map(([group, volume]) => [group, Number(volume.replace(/[^0-9.-]/g, ""))])), test.expected);
  const chart = buttons("Chart", 'document.querySelector(".result-toolbar")');
  if (test.chart === "disabled") {
    assert.equal(await evaluate(`Boolean(${chart})`), false);
  } else {
    await click(chart);
    const trace = await until('document.querySelector(".result-workspace .js-plotly-plot")?.data?.[0]');
    assert.ok(trace.hovertemplate.includes(test.unit), trace.hovertemplate);
    const [groups, values] = trace.orientation === "h" ? [trace.customdata, trace.x] : [trace.x, trace.y];
    assert.deepEqual(byGroup(groups.map((group, i) => [group, values[i]])), test.expected);
  }
}
async function get(path) {
  const response = await fetch(`${api}${path}`);
  assert.equal(response.ok, true);
  return response.json();
}

try {
  await command("Page.navigate", { url: dashboard });
  for (const [index, test] of cases.entries()) {
    await click(buttons(test.project));
    await click(buttons(test.dataset.split("::").at(-1)));
    await evaluate(`(() => {
      const input = document.querySelector('textarea[aria-label="Question for the analyst"]');
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value").set.call(input, ${JSON.stringify(test.question)});
      input.dispatchEvent(new Event("input", { bubbles: true }));
    })()`);
    await click('document.querySelector(\'button[aria-label="Send question"]:not(:disabled)\')');
    await until(`Boolean(${choices})`);
    assert.deepEqual(await evaluate(`[...${choices}.querySelectorAll('button')].map(b => b.innerText)`), Object.keys(test.options));
    assert.deepEqual(await get(`/projects/${index}/analyses`), []);

    await reload();
    await click(buttons(test.project));
    await until(`Boolean(${choices})`);
    assert.deepEqual(await evaluate(`[...${choices}.querySelectorAll('button')].map(b => b.innerText)`), Object.keys(test.options));
    assert.equal(await evaluate('document.querySelector("textarea").disabled'), false);

    const option = buttons(test.choice, choices);
    const clickedAt = await evaluate(`(() => { const option = ${option}; const start = performance.now(); option.click(); option.click(); return start; })()`);
    await until("Boolean(document.querySelector('.chat-result-card'))");
    const clickMs = Math.round(await evaluate("performance.now()") - clickedAt);
    assert.equal(await evaluate(`Boolean(${choices})`), false);
    await click('document.querySelector(".chat-result-card")');
    await checkReport(test);

    await reload();
    await click(buttons(test.project));
    await click(buttons("Saved Analyses"));
    await until("Boolean(document.querySelector('.analysis-entry'))");
    assert.equal(await evaluate('document.querySelectorAll(".analysis-entry").length'), 1);
    await click('document.querySelector(".analysis-entry")');
    await checkReport(test);
    assert.equal(await evaluate('document.querySelector(".result-question").innerText'),
      `Question ${test.question}`);

    const [saved] = await get(`/projects/${index}/analyses`);
    const plan = test.options[test.choice];
    const [output] = saved.analysisPackage.tables;
    assert.deepEqual(output.source.tables, plan.tables);
    assert.deepEqual(output.source.join_keys, plan.joins ?? []);
    assert.deepEqual(output.parameters.group_by, [test.group]);
    assert.deepEqual(output.parameters.filters.map(({ column, operator, value }) => [column, operator, value]),
      [[plan.date, ">=", "2025-01-01"], [plan.date, "<", "2026-01-01"]]);
    assert.equal(output.parameters.measures[0].column, test.choice);
    assert.equal(output.parameters.measures[0].operation, "sum");
    assert.equal(output.parameters.measures[0].unit, test.unit);
    assert.deepEqual(output.result.units, { [test.label]: test.unit });
    assert.equal(saved.analysisPackage.chart_scope.preference, test.chart);
    const { messages } = await get(`/projects/${index}/messages`);
    assert.equal(messages.length, 4);
    const assistant = messages.filter(message => message.role === "assistant");
    const diagnostics = await Promise.all(assistant.map(message => readFile(
      join(root, "workspace", "evaluations", "request-deadlines",
        `${JSON.parse(message.metadata_json).request_id}.json`), "utf8").then(JSON.parse)));
    assert.deepEqual(diagnostics.map(record => record.model_call_count), [1, 0]);
    assert.equal(diagnostics[1].status, "completed");
    console.log(JSON.stringify({ case: test.project, rows: test.expected, clickMs,
      backendMs: diagnostics[1].elapsed_ms, modelCalls: [1, 0], options: Object.keys(test.options).length }));
  }
} finally {
  socket.close();
}
