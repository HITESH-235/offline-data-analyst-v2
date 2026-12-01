# M4 generalization and regression verification

**Status: returned for independent review; local planner acceptance is incomplete.** No production files changed. The M2C path remains opt-in.

## Baseline and scope

- V2 checkout: `/home/hit235/Projects/offline-data-analyst-v2`
- Accepted M3B base and final pre-commit code revision: `64721b4d6878ea990a7a59674c2e3fca76312a42`
- `origin`: `git@github.com:HITESH-235/offline-data-analyst-v2.git`
- The tree was clean before evaluation. Changes are isolated fixtures, tests, and evaluation documentation; no application behavior was changed.
- Synthetic databases use six SQL fixtures under `server/tests/fixtures/m4/`. SQL and frozen wording are recorded in [the freeze](m4-generalization-freeze-2026-12-02.md).

## Independent reference results

The term **yield** is deliberately documented differently by database.

| Case | Bound definition and population | Independent contributors | Expected grouped result |
|---|---|---|---|
| Dispatch | `SUM(receipts.amount_eur)` for 2025 cleared settlements, through `receipts → settlements → territories`; label `Cleared yield`, EUR | Receipt IDs 101, 102, 105, 106; individual values 80, 40, 60, 15 | North 120 EUR; South 75 EUR; total 195 EUR |
| Production | `SUM(readings.mass_kg)` for 2025 finalized runs and commercial readings, through `readings → production_runs → regions`; label `Usable yield`, kg | Eligible IDs 201, 202, 205, 206, 207; contributing non-null IDs 201, 202, 205, 206 | North 25 kg; South 10 kg; total 35 kg. ID 207 has a null mass and contributes no numeric value. |
| Renamed schema | `SUM(transfers.amount_euro)` for cleared 2025 closeouts, through `transfers → closeouts → district_map`; label `Cleared transfer yield`, EUR | Transfer IDs 901, 902, 905, 906 | North 120 EUR; South 75 EUR; total 195 EUR |

These values and rows are independently checked with SQLite queries in the test, not generated from the plan. The SQL is preserved in the freeze. The repeated-observation controls show that joining raw sibling children would inflate Dispatch to North 240 / South 150 and Production to North 50 / South 20; both plans are rejected before table or chart publication. Equal-valued source observations remain distinct contributors.

For population retention, the `events` fixture contains `(1, area 1, 4)`, `(2, NULL, 5)`, `(3, orphan 99, 6)`. `PRAGMA foreign_key_check` reports the orphan. An unspecified population is rejected. Explicit `matched_only` reports 3 eligible source rows, 1 joined row and 2 unmatched rows, returning North 4. Explicit `retain` is currently unsupported and publishes no table/chart; V2 does not silently discard the null/orphan events.

## Controlled-plan results

The seven focused backend cases passed. They cover the three formulas and row sets above, same-name uploads with separate IDs and context revisions, a wrong measure, a misleading label, safe multi-hop joins, sibling fan-out, population loss, explicit-column analysis without context, the prepared choice route, documented unsupported metrics, and context replacement/stale choices.

- Correct documented calculations completed with metric-owned labels, units and pinned context revisions.
- The `fee_eur` draft labeled as yield was incomplete after the existing bounded repair opportunity; it produced no successful table, chart or saved report.
- Correct receipt values mislabeled `Gross revenue` were published only as `Cleared yield` in the result and chart metadata. The saved package contains the corrected label and same table rows.
- The valid prepared `Net amount` choice completed as 55 USD with zero model calls. The source is the two invoice rows; the gross alternative is 90 USD.
- `weighted_yield` is explicitly unsupported and returns no result or chart.
- Explicit and implied “change to 2024” follow-ups after a successful database-scoped baseline currently return a clarification saying that a successful stored specification cannot be identified. They do not guess or publish, but they fail the follow-up capability check. This is a general M2C history-loading limitation, not a wrong calculation. A scoped follow-up-context repair is recommended before enabling M2C.

## Outcome counts by verification track

| Outcome | Controlled offline plans | Local Ollama/dashboard |
|---|---:|---:|
| Correct completed reports | 6 (three documented schemas, prepared Net amount, explicit column sum, explicit matched-only population) | 1 (Net amount, 55 USD, after the user selected the prepared choice) |
| Necessary clarifications | 1 prepared metric choice | 2 (both `Show amount.` turns) |
| Unnecessary clarifications / unsupported follow-ups | 2 (explicit and implied year-change follow-ups after successful controlled baselines) | 0 completed follow-ups; the dependent live follow-up was blocked by the timed-out baseline |
| Appropriate unsupported outcomes | 2 (unsupported weighted metric; explicit unmatched-row retention) | 1 (weighted metric rejected from documented context before inference) |
| Rejected malformed/unsafe plans | 3 (wrong metric, unspecified join population, sibling-child fan-out) | 0 returned drafts to validate |
| Wrong successful publications | 0 | 0 |
| Planning timeouts | 0 | 3 (D1, P1, and one warm D1 retry) |

The stale prepared-choice click is a separate expected freshness rejection (0.027 s, no saved report added), not an analytical validation failure. The controlled wrong-metric draft used its bounded repair and still did not publish; it is counted as one rejected unsafe plan, not as a successful answer.

## Dashboard and local Qwen evidence

The real V2 dashboard and backend ran in isolated containers against the V2 checkout and temporary workspace. The browser uploaded three different SQLite schemas all named `observations.sqlite`, attached the matching contexts, and received distinct backend dataset IDs. M2C was explicitly enabled in the test UI. No hosted calls were made.

The first dashboard harness attempt uploaded a duplicate Dispatch file because its invocation supplied the wrong third fixture; attaching the choices context was correctly rejected, no chat question had been sent, and that isolated project was deleted before the real run. A second harness attempt returned a DOM node from a polling expression and hit a Chrome DevTools serialization error before a question; the poll was changed to return booleans. These setup attempts produced no model calls and are not counted as analyst outcomes.

The dashboard clarification for `Show amount.` displayed both documented choices. Choosing **Net amount** required zero further model calls and completed in 0.238 seconds end to end through the saved-plan executor. The result reopened in the dashboard as a one-row table, `Net amount (USD) = 55`. After replacing the active context through the dashboard, reopening still showed the original saved result and its original context revision. A second pending clarification was invalidated by a dashboard context replacement; selecting its old choice returned “Dataset context changed or is unavailable. Request a fresh analysis before running this saved action.” The saved-report count stayed at 1.

| Local turn/action | First result | Calls / repairs | Prompt and token evidence | Time |
|---|---|---:|---|---:|
| D1 `Show yield by sector for 2025 with a chart.` | Timed out in planning; no draft or publication | 1 / 0 | 4,206 full-input chars; preflight 1,210 tokens / 2,048; output usage unavailable | 120.001 s |
| P1 `Show yield by region for 2025 with a chart.` | Timed out in planning; no draft or publication | 1 / 0 | 4,088 chars; preflight 1,165 / 2,048; output usage unavailable | 120.001 s |
| `Show amount.` | Necessary clarification listing Billed amount and Net amount; no calculation | 1 / 0 | 2,119 chars; 511 input, 171 output, 682 total, 291 cached input; preflight 511 / 2,048 | 40.368 s |
| Click Net amount | Correct completed 55 USD result | 0 / 0 | No planner prompt | 0.238 s |
| D1 warm retry, exact same question | Timed out in planning; no draft or publication | 1 / 0 | 4,206 chars; preflight 1,210 / 2,048; output usage unavailable | 120.002 s |
| `Show weighted yield by sector.` | Correct explicit unsupported response from the documented unsupported-operation metadata | 0 / 0 | No planner prompt | 0.150 s |
| Second `Show amount.` for stale-action check | Necessary clarification | 1 / 0 | 2,119 chars; 511 input, 216 output, 727 total, 510 cached input; preflight 511 / 2,048 | 41.431 s |
| Click old Net amount choice after replacing context | Correct stale-action rejection; no report added | 0 / 0 | No planner prompt | 0.027 s |

The Ollama model was `qwen2.5-coder:7b`. All measured planner inputs fit the V2 preflight limit and `fits=true`; there is no evidence of request truncation. The two timed-out report attempts and warm retry returned no model usage or usable draft. Ollama did not report model-load duration. Cold/warm status of the first call therefore cannot be established; the D1 retry was warm (the model remained resident). The implied follow-up was not run live because neither unfamiliar-schema report produced a successful baseline. It remains unverified locally. The unsupported check was correctly stopped by the documented operation boundary before inference, so it does not measure Qwen’s unsupported-request interpretation.

Raw request diagnostics and browser records remain in the ignored isolated runtime directory `workspace/evaluations/m4-generalization-2026-12-02/runtime/`; IDs and safe summaries are included above. They contain no provider keys. Dashboard chart rendering/reopening was not observed live because both chart-requesting local reports timed out. Deterministic chart checks below verify the saved chart spec points at the exact independently verified table, and the frontend chart model maps North/South to 120/75 with EUR hover units.

## Checks and known failure

Commands were run with the existing backend/frontend containers; no dependencies were installed.

```sh
docker run --rm -v "$PWD/server:/app/server" -w /app/server -e PYTHONPATH=/app/server/tests --network offline-data-analyst_default offline-data-analyst-backend:latest python -m unittest test_m4_generalization -v
# 7 tests passed (8.154 s)

docker run --rm -v "$PWD/server:/app/server" -w /app/server -e PYTHONPATH=/app/server/tests --network offline-data-analyst_default offline-data-analyst-backend:latest python -m unittest test_shared_join_correctness.SharedJoinCorrectness.test_mixed_storage_groups_stop_and_typed_filters_use_exact_source_values test_shared_join_correctness.SharedJoinCorrectness.test_joined_numeric_predicates_match_exact_sqlite_contributing_rows -v
# 2 tests passed (1.800 s)

node --test client/tests/m4.chart.test.mjs
# 1 test passed

node --check client/tests/m4.dashboard.mjs
git diff --check
# both passed

docker run --rm -v "$PWD/server:/app/server" -w /app/server -e PYTHONPATH=/app/server/tests --network offline-data-analyst_default offline-data-analyst-backend:latest python -m unittest test_planner_budget -v
# 10 passed, 1 inherited failure
```

The planner-budget suite fails `test_compact_contract_keeps_semantic_boundaries`: `self.assertLess(len(text), 6000)` sees 6,056 characters. This is a suite assertion failure on the unchanged M3B baseline; no prompt or production code was modified. Keep it distinct from local model input: the actual Qwen preflight counts were 1,210, 1,165 and 511 tokens, each below 2,048. The repository’s older reference to a “6,056-character assertion” is confirmed by this test output, not by the actual local token budget.

## Capability matrix and review gate

| Capability | Result |
|---|---|
| Documented metrics across Dispatch, Production, renamed schema | **Supported** by controlled-plan/SQLite checks; live local calculations **unverified** due timeouts |
| Correct output identity, label and units | **Supported** by semantic-boundary tests |
| Safe declared multi-hop aggregation | **Supported** for tested many-to-one paths |
| Sibling fan-out or unproven population | **Restricted**; rejected before publication unless `matched_only` is explicit and exclusions are reported |
| Preserve unmatched/orphan source rows in ordinary joined aggregation | **Unsupported** on tested path; explicit retain rejected, not silently approximated |
| Prepared metric clarification | **Supported**; choice execution adds zero model calls |
| Context replacement, historical provenance and stale-action protection | **Supported** in controlled tests and representative dashboard flow |
| Database-scoped explicit/implied follow-ups | **Restricted/unverified**; currently clarifies instead of inheriting a valid prior successful specification |
| Unfamiliar-schema local planner correctness | **Unverified** for D1/P1 due 3 planning timeouts; no wrong publication occurred |
| Dashboard reopened chart values | **Unverified live**; covered deterministically by saved table/chart linkage and chart-model tests |

**Recommendation before M2C enablement:** repair the M2C successful-specification history boundary so an explicit or implied follow-up can inherit the exact prior database-scoped spec, while retaining database identity and context freshness checks. Separately investigate the local planning timeouts with a safe latency diagnosis; do not claim local readiness or speedup from this run. M4 is returned for independent review, not accepted by this verification.
