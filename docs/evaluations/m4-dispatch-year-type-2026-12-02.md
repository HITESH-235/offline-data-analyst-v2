# M4 Dispatch year-filter correction

**Baseline:** `5fc571acc1333f97bb3cf4959725d6a9a7a1b573`

**Code commit:** `5154ab5897b72cea4a662a857be76314d43539c2`
**Status:** typed filter correction verified deterministically; M4 local product gate remains incomplete.

## Root cause and correction

The pinned SQLite snapshot already contained each table's declared `data_types`. `MetricReview.planning_context()` omitted those types from the M2C catalog, while the compact M2C contract did not explain how SQLite declarations map to the typed predicate enum. Validator A checked the filter columns' bindings but not their declared types or literal types. The captured long-deadline request therefore reached scope confirmation with `settlement_year` represented as text and failed only when the executor applied the filter.

The shared M2C catalog now includes the pinned types. Its compact contract says that the accepted `value_type` enum is `date|number|string|boolean`, and maps SQLite INTEGER/REAL/NUMERIC declarations to `number` and TEXT/CHAR to `string`. Validator A checks declared source types and literal types before confirmation. The operation schema and accepted `value_type` values are unchanged; no string-to-number conversion was added. Invalid numeric precision remains rejected by the existing raw-JSON number decoder.

## Deterministic evidence

Independent SQLite controls on the unchanged Dispatch fixture:

```sql
SELECT r.receipt_id,t.sector,r.amount_eur
FROM receipts r JOIN settlements s USING(settlement_id)
JOIN territories t USING(territory_id)
WHERE s.settlement_year=2025 AND s.state='cleared'
ORDER BY r.receipt_id;
-- (101, North, 80), (102, North, 40), (105, South, 60), (106, South, 15)

SELECT t.sector,SUM(r.amount_eur)
FROM receipts r JOIN settlements s USING(settlement_id)
JOIN territories t USING(territory_id)
WHERE s.settlement_year=2025 AND s.state='cleared'
GROUP BY t.sector ORDER BY t.sector;
-- North 120 EUR; South 75 EUR
```

The normal-chat route regression confirms that an integer `2025` with `value_type: number` reaches scope confirmation, then produces the expected two groups, contributing receipt IDs, required chart, and matching reopened saved result. A string `"2025"` on the INTEGER column is rejected before confirmation/execution; repeating it in the one existing repair slot still produces no completed result or chart. The invalid `value_type: integer` alias is also rejected rather than normalized. A raw unrepresentable decimal predicate is rejected before a confirmable proposal, preserving M2 safeguards.

Final focused command (15 tests passed):

```sh
docker run --rm -v "$PWD/server:/app/server" -w /app/server \
  -e PYTHONPATH=/app/server/tests --network offline-data-analyst_default \
  offline-data-analyst-backend:latest python -m unittest \
  test_m4_generalization \
  test_numeric_publication.NumericPublication.test_raw_plan_predicate_contract \
  test_numeric_publication.NumericPublication.test_file_numeric_predicates_match_sqlite_for_896_cases \
  test_shared_join_correctness.SharedJoinCorrectness.test_joined_numeric_predicates_match_exact_sqlite_contributing_rows -v
```

The broader affected M1–M3B/M4 selection previously ran 88 tests: 87 passed. Its only failure was the inherited planner-budget assertion, `6056 not less than 6000`. Reproducing `test_planner_budget.PlannerBudget.test_compact_contract_keeps_semantic_boundaries` after this change gives the same 6,056-character failure; the change affects only the separate M2C contract, not `planner_instructions()`.

## Local Qwen2.5-Coder 7B attempts

All requests used the frozen question `Show yield by sector for 2025 with a chart.` and isolated SQLite uploads. The product setting remained 120 seconds. M2C stayed opt-in. Ollama reported CPU inference. Full prompt characters were 3,387 in these M2C requests; request diagnostics count system plus user input characters separately.

| Attempt | State / contract | Preflight | Calls / repairs | Outcome |
|---|---|---:|---:|---|
| Product, first typed-context revision | Cold; before the explicit enum mapping was added | 1,300 / 2,048 tokens; runtime context not reported | 1 / 0 | Timed out at 120.001 s. Model loaded in 12.62 s; prompt processing reported 512 tokens at 15.52 s and 1,024 at 30.01 s; generation progressed to at least 318 tokens (~4.7 tokens/s). No final token usage or draft. |
| 300-second diagnostic, before enum mapping | Warm | 1,350 / 2,048 | 2 / 1 | First call returned in 209.5 s (1,350 input, 751 output, 316 cached input tokens). Draft used invalid `value_type: integer`; the existing enum validator rejected it. The one repair had about 90 s left and timed out at the 300 s request deadline. |
| Product, final enum-mapped contract | Warm | 1,360 / 2,048; 4,096 runtime context | 1 / 0 | Timed out at 120.008 s. Ollama showed prompt progress and generation to at least 547 tokens (~6.5 tokens/s); app usage counters were unavailable. No result or saved chart. |
| 300-second diagnostic, final enum-mapped contract | Warm, cached prefix | 1,310 / 2,048; 4,096 runtime context | 1 / 0 | First-pass plan validated at 116.623 s (1,310 input, 564 output, 336 cached input tokens). It used numeric `2025` and `value_type: number`, and asked for scope confirmation. Per instruction this diagnostic was not confirmed or published and does not count as product success. |

Prompt token counts vary slightly across runs because each isolated upload has a different generated dataset ID, which changes tokenization despite the same character count. The 120-second final run is the controlling product result: it timed out. No final live table/chart was available to reopen, and the dependent live year-only follow-up is blocked. The correct final diagnostic plan is retained for inspection only.

## Raw evidence

Local ignored evidence is under `workspace/evaluations/m4-dispatch-year-type-2026-12-02/runtime/`:

- `product-120-final/`: final 120-second request JSON, event stream, Ollama log, preflight, saved-analysis inventory, and request diagnostics.
- `diagnostic-300-final/`: final-contract diagnostic event stream, accepted draft, Ollama log, preflight, and request diagnostics.
- `diagnostic-300/`: earlier diagnostic showing the invalid `value_type: integer` draft and timed-out repair.
- The original frozen fixture and documented context remain under `server/tests/fixtures/m4/` and `workspace/evaluations/m4-generalization-2026-12-02/runtime/contexts/`; neither was modified.

The code and controlled-route behavior are ready for independent review. M4 remains incomplete until the frozen Dispatch request completes under the unchanged 120-second product path and its result/chart plus year-only follow-up are verified. No frontend changes, hosted calls, deadline changes, or default M2C enablement were made.
