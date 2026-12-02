# M4 three-track verification — 2026-12-02

## Revision and scope

- V2 checkout: `/home/hit235/Projects/offline-data-analyst-v2`
- Starting revision: `aa97f6a01c8a9384bd73471e2c11fe29d5595ee9` (clean `main`, two local documentation commits ahead of `origin/main`).
- No application, planner prompt, fixture, provider configuration, product deadline, or host power setting changed. M2C remains opt-in.
- Test data and exact questions remain the frozen M4 set in [the freeze](m4-generalization-freeze-2026-12-02.md). Its independent SQL yields receipt IDs 101, 102, 105 and 106; North €120, South €75. For 2024 the only qualifying receipt is 104, North €900.

## Track A — controlled plans and hosted interpretation

**Controlled normal-chat path: pass.** The focused M4 tests use the normal chat, plan validation, executor, publication, saved-analysis and reopen routes with controlled planner responses. The suite verifies the Dispatch result, receipt contributors, EUR label/unit, saved chart/table agreement, and explicit and implied year changes. Both follow-ups changed only the year and matched the 2024 SQL control. No model calls are involved in these controlled tests.

The exact focused command passed **4 tests** in 4.437 seconds:

```sh
docker run --rm -v "$PWD/server:/app/server" -w /app/server \
  -e PYTHONPATH=/app/server/tests --network offline-data-analyst_default \
  offline-data-analyst-backend:latest python -m unittest \
  test_m4_generalization.M4GeneralizationTest.test_sql_freeze_and_correct_cross_schema_reports_reopen_with_bound_units \
  test_m4_generalization.M4GeneralizationTest.test_explicit_database_year_followup \
  test_m4_generalization.M4GeneralizationTest.test_implied_database_year_followup \
  test_m4_generalization.M4GeneralizationTest.test_dispatch_integer_year_filter_uses_declared_type_and_preserves_numeric_safeguards -v
```

**Hosted normal-chat check: pass for calculation and persistence.** A fresh isolated project used OpenRouter model `nvidia/nemotron-3.5-super-vl:free`, one planner call, no repair, and the frozen question `Show yield by sector for 2025 with a chart.` The plan bound the three intended sources (`receipts`, `settlements`, `territories`), both declared joins, 2025/cleared filters, and `SUM(amount_eur)` grouped by sector. It reached a scope-confirmation action; confirmation used zero additional model calls. The report reopened once with receipt contributors 101/102/105/106, North 120 and South 75, EUR, and a bar chart whose reopened table values matched the SQL result. The pinned context revision was retained.

- Provider-reported usage: 1,476 input, 1,093 output, 2,569 total tokens (571 reasoning tokens).
- Planner call 9.489 s; chat end-to-end to confirmation 9.665 s; confirmation 0.163 s.
- Presentation deviation: despite the explicit chart request, the draft said `chart_scope.preference=automatic` and requested an in-chat table. The chart was still produced and verified. This is not a numeric failure, but the presentation preference was not represented as explicitly as requested.

## Track B — local Qwen2.5-Coder 7B report and follow-up

The frozen question and fixture were sent through normal V2 chat to local Ollama `qwen2.5-coder:7b`. No hosted provider was involved. Prompt contract was 1,410 characters; catalog 2,301; question 43; assembled user prompt 3,387 characters. It fit the 2,048-token preflight cap with no truncation. Model runtime context was 4,096. Temporary diagnostic deadline was 600 seconds; the production default remains 120 seconds.

| Attempt | Residency / outcome | Calls, repairs | Tokens and duration |
|---|---|---:|---|
| Initial attempt | Cold. First plan wrongly added sibling `service_fees`, making `amount_eur` ambiguous; validator rejected before execution. One bounded repair began, but the request timed out at 300 s. No result/chart was published. | 2 calls, 1 repair attempt | First call 1,330 in / 718 out; repair usage unavailable. First call 175.492 s; repair got the remaining 124.2 s and did not finish. |
| Retry | Warm model and prompt-cache hit. First plan passed validation and preserved the correct source, joins, filters, formula, grouping and unit. It returned confirmation; no repair. | 1 call, 0 repairs | 1,330 input / 571 output / 1,901 total; 1,324 cached input. Planner 93.557 s; chat end-to-end to confirmation 93.965 s. |

The successful retry was confirmed through the existing action path (zero model calls, 0.199 s). Saved and reopened result was North €120 and South €75 with receipt IDs 101, 102, 105 and 106. Its chart was a bar chart over the same `yield_by_sector` table and reopened values matched. The year-only follow-up `Show the same breakdown for 2024.` used the stored successful specification without a planner call, asked for the existing scope confirmation, and changed only the year. After confirmation (zero model calls, 0.150 s), it reopened as North €900 from receipt 104. Source tables, join keys, measure, grouping, non-year filters, EUR and context revision were preserved; both reopened chart data sets agreed with SQL.

The retry's model draft used label `Yield`; the backend correctly published the context-authoritative label `Cleared yield`. It also chose automatic chart preference and in-chat table despite the requested chart; a chart was present and verified. This is a presentation-selection deviation to retain in the interpretation findings.

**Interpretation:** the cold attempt failed due to a plan-format/source-binding mistake plus a slow bounded repair, not truncation. The warm retry passed first try in under 94 seconds, but its backend was configured with the 600-second diagnostic budget. It demonstrates a correct completion at that observed latency, not a strict run under the 120-second product setting. Thus the product default is unchanged and cold-start readiness under 120 seconds remains unverified. No speedup claim is made.

## Track C — runtime and host measurements

- Ollama reports Qwen 2.5 Coder as Qwen2 architecture, 7.6B parameters, Q4_K_M quantization, 32,768 model context. The application request context was 4,096.
- `ollama ps` reported 100% CPU. Ollama logs load the CPU backend and CPU model/KV buffers; the container had no device mappings or device requests. Host has Intel Core Ultra 9 285H (16 logical CPUs) and Intel Arc Pro 130T/140T graphics; `nvidia-smi` is unavailable. The observed Ollama path did not use a GPU.
- Host power profile and ACPI platform profile were both `performance`; CPU scaling governor was `powersave`. No setting was changed. The host was not idle (Docker Desktop VM and browser processes were active), though no other Ollama evaluation overlapped the requests.
- Ollama's successful planner call logged prompt evaluation of 6 uncached tokens in 0.949 s and generation of 571 tokens in 92.577 s (6.16 tokens/s). Diagnostics reported 1,324 cached input tokens; Ollama's reported prompt-eval token count excludes the cached portion. Model was already warm, so no model load occurred on that call.

A reversible same-prompt direct Ollama microbenchmark was run after the report workflow, using fixed `qwen2.5-coder:7b`, JSON format, temperature 0, seed 42, context 4,096 and `num_predict=16`. The prompt was `Return JSON only: {"ok":true}. Do not add keys or prose.` Both outputs decoded to exactly `{"ok":true}`.

| Microbenchmark | Load | Prompt eval (45 tokens) | Generation (6 tokens) | Total / host HTTP |
|---|---:|---:|---:|---:|
| Cold minimal | 4.581 s | 1.803 s | 0.757 s | 7.144 / 7.151 s |
| Warm minimal | 0.002 s | 0.744 s | 0.743 s | 1.492 / 1.499 s |

An earlier cold probe requested a 32-element JSON array but capped generation at 80 tokens; it returned malformed/truncated JSON and is retained as a failed benchmark attempt. The minimal comparison avoids that output-length confound. This tiny direct API benchmark isolates cold load and short-request costs; it is not an analytical-plan latency comparison and does not establish a full-request speedup.

The principal measured cost in the successful analytical request was token generation, not model loading: cached warm planning still generated 571 tokens at about 6.16 tokens/s. The available evidence does not justify a V2 planner or executor change. A future power-policy A/B would need authorization because the governor is `powersave`; changing it may increase thermals, fan noise and energy use. No single-flight limiter is recommended from this uncontended evidence.

## Verification, known failure, and gate

A broader focused regression command passed **15 tests** in 17.417 seconds:

```sh
docker run --rm -v "$PWD/server:/app/server" -w /app/server \
  -e PYTHONPATH=/app/server/tests --network offline-data-analyst_default \
  offline-data-analyst-backend:latest python -m unittest \
  test_m4_generalization \
  test_numeric_publication.NumericPublication.test_raw_plan_predicate_contract \
  test_numeric_publication.NumericPublication.test_file_numeric_predicates_match_sqlite_for_896_cases \
  test_shared_join_correctness.SharedJoinCorrectness.test_joined_numeric_predicates_match_exact_sqlite_contributing_rows -v
```

The inherited planner-budget test was run separately and still fails: assembled contract text is **6,056 characters** against a **6,000-character** assertion. This is distinct from the local token preflight: the actual frozen prompt fit at 1,330 / 2,048 tokens.

Exact budget-test command:

```sh
docker run --rm -v "$PWD/server:/app/server" -w /app/server \
  -e PYTHONPATH=/app/server/tests --network offline-data-analyst_default \
  offline-data-analyst-backend:latest python -m unittest \
  test_planner_budget.PlannerBudget.test_compact_contract_keeps_semantic_boundaries -v
```

The direct cold/warm microbenchmark used the request body and decoder in [`raw/runtime/ollama-bench.py`](m4-three-track-2026-12-02/raw/runtime/ollama-bench.py). The same script/request was run after `docker exec ollama ollama stop qwen2.5-coder:7b` for `cold-minimal`, then immediately for `warm-minimal`, inside the isolated V2 container. No variables changed between the successful pair.

Raw planner diagnostics, full local/hosted chat streams, exact verification JSON, and cold/warm API responses are in [`raw/`](m4-three-track-2026-12-02/raw/). The original Ollama logs and host/runtime captures are byte-preserved in [`raw/runtime-capture.tar.gz`](m4-three-track-2026-12-02/raw/runtime-capture.tar.gz); it contains runtime logs with original trailing whitespace, so the archive can be unpacked for exact review. The ignored runtime directory also retains the original workspace captures. The original frozen questions, SQL, and fixtures remain in their existing paths. No key or private environment file is included.

| Area | Evidence-backed status |
|---|---|
| Controlled report, chart, saved reopen and year-only follow-up | **Pass** |
| Hosted natural-language report and saved reopen | **Pass**, with a presentation-preference deviation noted above |
| Local natural-language report and year-only follow-up | **Pass under 600-second diagnostic configuration**, one cold failed attempt and one warm first-pass success |
| Strict product 120-second local completion | **Unverified on this revision**; successful request took 93.965 s under the diagnostic budget, but was not rerun with the 120-second setting |
| Local performance source | **CPU-only observed**, Q4_K_M, warm generation about 6.16 tokens/s |
| Planner budget assertion | **Fail**, inherited 56 characters over its test cap |

M2C remains opt-in. This report records the requested three tracks but does not claim independent M4 acceptance or production readiness. The next useful decision is whether to authorize a controlled CPU-governor A/B, then separately rerun the same local analytical request under the unchanged 120-second setting.
