# M4 targeted reliability pass — 2026-12-02

## Reconciliation and scope

- V2 checkout: `/home/hit235/Projects/offline-data-analyst-v2`, branch `main`.
- Starting revision: `32e49be8b4a34ee9fb45817fe07f6d7c0e77d2c4`, clean index; three existing local documentation commits ahead of `origin/main`.
- No intervening edits were present at the start. This pass changes only M2C prompt guidance and focused regressions/budget assertion. M2C remains opt-in. Product deadline stays 120 seconds. No host settings, provider configuration, credentials, datasets, or V1 files were changed.
- The frozen questions and SQL controls are in [the M4 freeze](m4-generalization-freeze-2026-12-02.md). Six attempt records and raw normal-chat streams are preserved in [`raw/`](m4-final-reliability-2026-12-02/raw/). Existing prior M4 reports and evidence remain unchanged.

## Captured extra-source failure

The original local draft is preserved in [`the earlier 300-second request diagnostics`](m4-three-track-2026-12-02/raw/local/request-diagnostics-300.json). Its plan correctly selected the Dispatch metric and intended relationship chain, but added the related `service_fees` table alongside `receipts`, `settlements`, and `territories`. Both `receipts` and `service_fees` expose `amount_eur`; the unqualified measure therefore failed the validator's exact-source-binding check (`Every input column needs an exact, unambiguous source binding`). Execution did not begin. A bounded repair repeated the extra table; the old request then exhausted its 300-second diagnostic deadline without a report. This is a planner source-selection/contract failure, not bad context retrieval, execution, or publication. Validation and repair failed safely.

A minimal controlled replay now submits that same four-table shape twice through normal chat. The new focused test asserts that validation rejects it, the executor is never called, and no successful result, chart, or saved report is created. It passes. The M2C-specific contract now says to select the documented measure table and only tables required by the formula or requested fields, not sibling tables merely because they are related or have similar columns. All six live drafts in this pass omitted `service_fees` and selected the correct schema sources.

## Chart-preference finding

The earlier captured explicit-chart request is a real preference mismatch, not a stale expectation: the M2C-specific prompt allowed `automatic`, and a confirmed scalar result had no chart although the user asked for one. The shared general contract already described chart preferences, but the M2C route overrides it with `METRIC_CONTRACT`; that specialized contract was the failing boundary. It now explicitly maps a requested chart to `required`, an explicit decline to `disabled`, and silence to `automatic`, and states that a required chart is necessary for completion and table display does not change chart preference.

The new focused normal-chat regression checks required-chart and disabled-chart drafts and verifies publication accordingly. All six local requests explicitly asked for a chart, and each first draft set `required`. The four completed reports each published one chart whose values match the saved/reopened table. The two invalid plans published no chart. A failed plan is not counted as a chart-preference success at publication, even though its draft carried the right preference.

## Six local-model requests

All six used normal V2 database-scoped chat with the same Qwen2.5-Coder 7B Q4_K_M CPU runtime, frozen wording/data/context per schema, fresh isolated project, one request at a time, and a 600-second **diagnostic** request budget. No repair call was made. “Cold” means `ollama ps` showed no resident model immediately before the request; “warm” means it showed the 5.1 GB runner resident on CPU with 4,096 context. Host profile was `performance`, ACPI platform profile `performance`, CPU governor `powersave`; no host setting was changed.

| Attempt | Schema / state | First plan validity | Semantic status and result | Calls / repairs | Input → output tokens (cached input) | Model call / end-to-end |
|---|---|---|---|---:|---:|---:|
| 01 | Dispatch, cold | Valid | Semantically correct; complete, North €120, South €75; receipts 101, 102, 105, 106; chart and reopened report match SQL | 1 / 0 | 1,430 → 556 (0) | 151.717 / 152.135 s |
| 02 | Dispatch, warm | Valid | Semantically correct; complete, same sources, population, values, unit and reopened chart | 1 / 0 | 1,410 → 536 (417) | 130.356 / 130.523 s |
| 03 | Dispatch, cold | Invalid | Intended sources/formula/filters/grouping and `required` chart were present, but execution semantics are unverified. Safe incomplete: `chart_scope.top_n: null` (also unused null table limit); no execution, completed report, saved result, or ready chart | 1 / 0 | 1,410 → 611 (0) | 156.331 / 156.500 s |
| 04 | Dispatch, warm | Invalid | Same intended scope and safe validation rejection; execution semantics unverified; no execution, completed report, saved result, or ready chart | 1 / 0 | 1,440 → 636 (416) | 126.623 / 126.817 s |
| 05 | Production, cold | Valid | Semantically correct; complete, North 25 kg, South 10 kg; source rows 201–207, non-null measure contributors 201, 202, 205, 206; chart/reopen match SQL | 1 / 0 | 1,378 → 628 (0) | 135.815 / 136.002 s |
| 06 | Production, warm | Valid | Semantically correct; complete, same source, population, values, unit and reopened chart | 1 / 0 | 1,348 → 611 (417) | 121.056 / 121.218 s |

The Dispatch plans bound `SUM(receipts.amount_eur)` by `territories.sector`, with the frozen 2025/cleared population and EUR. The captured filter used the documented receipt-level `record_state='cleared'` mirror plus `settlement_year=2025`; independent SQL confirmed the same contributing receipt identities and totals. Production used `SUM(readings.mass_kg)` by region, filtered to year 2025, finalized runs and commercial observations; SQL confirmed North 25 and South 10 kg. The null mass on reading 207 remained excluded by `SUM` semantics.

Counts: **4 correct completed reports, 2 safe validation failures, 0 wrong publications, 0 repairs, 0 timeouts at the diagnostic 600-second cap, 0 provider failures.** The two safe failures had the intended sources, measure, grouping, filters, unit context and required chart preference in their drafts, but did not pass typed validation; execution semantics remain unverified, so they are not counted as successful reports. There were no unintended chart preferences in the six drafts. Exact SQL, diagnostics, request/confirmation streams, saved reports and reopen responses are in each [`raw/01-…` through `raw/06-…`](m4-final-reliability-2026-12-02/raw/).

### Product deadline and timeout recommendation

Every planner call took 121.056–156.331 seconds and every end-to-end request took 121.218–156.500 seconds. Thus all six would exceed the unchanged 120-second product deadline; the faster result is still 1.056 seconds over it at model-call level. The 600-second diagnostic runs are evidence of eventual behavior, not product-deadline success. This is the clearest remaining reliability blocker.

The six current attempts needed no repair. The prior captured extra-source attempt did make a repair call and reached its 300-second diagnostic deadline before a corrected plan returned, but it used the prior prompt and is not a like-for-like measurement for this final revision. A **provisional local timeout recommendation is 360 seconds**: twice the worst observed end-to-end call (313 seconds) plus 47 seconds of margin for coordination/validation/publication. This should be measured with a bounded repair before adoption; one sample cannot establish an upper bound. Keep hosted deadlines independent and leave the product default unchanged until that check and independent review pass.

The six attempts were run sequentially with the preserved harness (`raw/run_attempt.py`) against the isolated backend on port 18029, with `CHAT_REQUEST_TIMEOUT_SECONDS=600`; no concurrent Ollama request was active. The invocation sequence was:

```sh
python docs/evaluations/m4-final-reliability-2026-12-02/raw/run_attempt.py 1 dispatch cold
python docs/evaluations/m4-final-reliability-2026-12-02/raw/run_attempt.py 2 dispatch warm
python docs/evaluations/m4-final-reliability-2026-12-02/raw/run_attempt.py 3 dispatch cold
python docs/evaluations/m4-final-reliability-2026-12-02/raw/run_attempt.py 4 dispatch warm
python docs/evaluations/m4-final-reliability-2026-12-02/raw/run_attempt.py 5 production cold
python docs/evaluations/m4-final-reliability-2026-12-02/raw/run_attempt.py 6 production warm
```

The lifecycle can support provider-specific budgets without a new execution path: `RequestControl` owns the deadline and publication fence, the stream advertises `X-Request-Timeout-Seconds`, and the frontend watchdog adopts that server budget. Existing heartbeat/stage events, `ChatProgress`, and its elapsed timer already show planning/repair status; stream disconnect triggers cancellation and the publication fence. Progress is stage/elapsed only: the current model call is non-streaming, and no per-token inference progress is available. A provider-specific local budget is justified by the measured overrun; new progress UI is not required for this pass.

Ollama's per-request diagnostic provides combined model-call duration and provider token counts, but not separate model-load, prompt-evaluation, and generation durations. Cold/warm state is established from pre-request `ollama ps`, not native load timing. The captured Ollama log stream for this run was empty. No token-per-second or stage breakdown is claimed.

## Prompt-size check and stale assertion

The obsolete test compared `len(planner_instructions())` to 6,000: it measured **6,056 characters**, not tokens. There is no product requirement for a 6,000-character contract. Product preflight counts the complete local-model input using the Qwen tokenizer and a safe effective limit of 2,048 tokens. The six actual requests were **1,348–1,440 input tokens**, all reported as fitting; none was truncated. Warm calls reported a 4,096 runtime context. Cold preflight could not query runtime context before model load (`null`), but still used the 2,048-token safe cap. The revised M2C system contract measured 1,872 characters; the user-side catalog/question payload was 3,387 characters for Dispatch and 3,248 for Production; combined system plus user input was 5,259 and 5,120 characters respectively. Character counts are reported as characters, not token estimates.

The test no longer treats a 6,000-character limit as product behavior; semantic-contract assertions and the real tokenizer budget tests remain. This pass made no unrelated prompt compaction.

## Changed files and focused verification

- `server/app/llm/planner.py` — generic M2C source-minimization and explicit chart-preference instructions.
- `server/tests/test_m4_generalization.py` — extra sibling source is rejected before execution/publication.
- `server/tests/test_metric_rereview.py` — explicit requested/disabled chart preference exercised through normal chat and publication.
- `server/tests/test_planner_budget.py` — removes stale character-count-as-budget assertion while retaining contract and token-budget coverage.

Focused command (no full M4 suite):

```sh
docker run --rm -v "$PWD/server:/app/server" -w /app/server \
  -e PYTHONPATH=/app/server/tests --network offline-data-analyst_default \
  offline-data-analyst-backend:latest python -m unittest -v \
  test_planner_budget test_m4_generalization \
  test_metric_rereview.MetricReviewCorrections.test_documented_metric_prompt_binds_explicit_chart_preference
```

Result: **25 tests passed** in 13.231 seconds. This includes the focused M4 correctness/follow-up controls, M2C source rejection, chart-preference publication, and existing token-budget checks. No frontend files changed, so no frontend build was run. `git diff --check` is required before handoff.

## Gate and remaining limitations

The six-request diagnostic acceptance has zero wrong publications; the four completed saved reports retained their metric/context evidence and reopened charts matched SQL. The other two requests stopped safely on invalid optional fields, so they are not successful answers. Chart preference is now represented correctly on the final plans, and the stale character assertion is corrected. However, the measured local planning times exceed the 120-second product deadline, and the six-run diagnostic budget did not exercise repair on this revision. Therefore **do not enable M2C**. Keep it opt-in until a local deadline policy is independently reviewed and a bounded repair/latency check is run. No independent M4 acceptance verdict is claimed.
