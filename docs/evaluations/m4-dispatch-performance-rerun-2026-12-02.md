# M4 Dispatch performance-profile rerun

## Reconciliation

- Starting checkout: V2 `main`, clean at `501678e4cceb1feff76a99eddcb3ebcc4dd36d5a`; this includes code commit `5154ab5` (`fix: bind documented filters to declared types`) and its handoff commit.
- Existing worktree and index were clean. `git diff --check` passed. No application code, prompt, fixture, or provider settings changed in this pass.
- M2C remains opt-in. The product request deadline was read inside the isolated backend as 120 seconds, with no timeout override.

## Deterministic checks

Focused regression command:

```sh
docker run --rm -v "$PWD/server:/app/server" -w /app/server \
  -e PYTHONPATH=/app/server/tests --network offline-data-analyst_default \
  offline-data-analyst-backend:latest python -m unittest \
  test_m4_generalization \
  test_numeric_publication.NumericPublication.test_raw_plan_predicate_contract \
  test_numeric_publication.NumericPublication.test_file_numeric_predicates_match_sqlite_for_896_cases \
  test_shared_join_correctness.SharedJoinCorrectness.test_joined_numeric_predicates_match_exact_sqlite_contributing_rows -v
```

Result: **15 tests passed** in 18.689 seconds.

Inherited budget assertion, run separately:

```sh
docker run --rm -v "$PWD/server:/app/server" -w /app/server \
  -e PYTHONPATH=/app/server/tests --network offline-data-analyst_default \
  offline-data-analyst-backend:latest python -m unittest \
  test_planner_budget.PlannerBudget.test_compact_contract_keeps_semantic_boundaries -v
```

Result: inherited failure remains: 6,056 characters against the 6,000-character assertion.

## Power and live run

Before inference, `powerprofilesctl set performance` was applied and verified. `powerprofilesctl get` returned `performance`; the profile listed `Degraded: no`; `/sys/firmware/acpi/platform_profile` returned `performance`. The exposed CPU frequency governor remained `powersave` and is recorded as a platform caveat.

The frozen request was `Show yield by sector for 2025 with a chart.` The unchanged 2025 SQLite oracle returned:

- Receipt rows: `(101, North, 80)`, `(102, North, 40)`, `(105, South, 60)`, `(106, South, 15)`.
- Groups: North **120 EUR** from receipts 101 and 102; South **75 EUR** from receipts 105 and 106.

The selected model was `qwen2.5-coder:7b` through normal V2 `/api/v1/chat/message/stream`, using the isolated current-V2 backend and the original fixture/context. Preflight was 1,370 input tokens against an effective 2,048-token limit (runtime context 4,096); no truncation. Product deadline was 120 seconds.

An initial request diagnostic (`62486429-bcf2-4b72-99ec-f283740ad52f`) in the isolated runtime started at 04:43:47 local and timed out at 120 seconds. Ollama had no runner in the last pre-request snapshot at 04:42:49, so this attempt was probably cold, but runner state was not sampled at the exact request start. A second recorded stream (`df94ccdf-89f9-42f0-9c99-84e0d06a00ce`) began 15 seconds later, at 04:44:02; its pre-request `ollama ps` showed the 7B model loaded, so it was warm. It also timed out at 120.004 seconds. The second request was **not a clean isolated timing comparison**: it overlapped the first request on the same Ollama runner. The evidence does not establish why that first request was already present, so both attempts are retained rather than attributing one to a particular source.

For the streamed request, V2 recorded one planner call, zero repairs, 3,387 prompt characters (1,410 contract, 2,301 catalog, 43 question), and unavailable provider token usage. Ollama's captured log shows 1,370 prompt tokens and generation progressing to 314 tokens at about 4.89 tokens/second before cancellation. It reported prompt processing at 34.16 seconds; separate model-load timing was not exposed. Because the two requests overlapped, these Ollama phase timings are observations and cannot be treated as uncontended per-request timings. The stream ended `timed_out` at 120,004 ms; no plan was published.

No completed analysis or saved chart exists (`GET /api/v1/projects/{project_id}/analyses` returned `[]`). Since the report did not complete, chart/table reopening and the dependent live year-only follow-up were **blocked**. No longer-deadline run or hosted call was made.

## Raw evidence

Ignored local artifacts are under:

`workspace/evaluations/m4-dispatch-year-type-2026-12-02/runtime/product-120-performance/`

They include both request diagnostics, the streamed NDJSON response, Ollama log, preflight, power-profile readings, fixture database, independent SQL output, and the empty saved-analysis response. The original frozen questions, fixture, and prior handoffs were left unchanged.

## Outcome

M4 remains **incomplete**. The typed year-filter regression correction remains covered by the focused deterministic suite, but the required local Dispatch report and its live follow-up were not verified. The next useful run should isolate one request at a time; a report timeout under the unchanged 120-second deadline remains a blocker, not evidence of calculation correctness.
