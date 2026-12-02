# M4 local inference bottleneck check

## Baseline and scope

- Checkout: `/home/hit235/Projects/offline-data-analyst-v2`; started at `d50d2e4c43cada7bbb70e361f48885ac26d8fa05`, clean (`main`, one local evidence commit ahead of origin). That revision contains the verified Dispatch filter-type correction from `5154ab5` and the preceding handoffs.
- No `AGENTS.md` applies in this checkout. `docker-compose.yml` and the V2 chat/planner request path were inspected. No code, prompt, fixture, model setting, or host power setting was changed.
- M2C remains opt-in. The isolated backend reported the existing 120.0-second product deadline.

## Deterministic checks

The focused command completed successfully: **15 tests passed** in 16.644 seconds.

```sh
docker run --rm -v "$PWD/server:/app/server" -w /app/server \
  -e PYTHONPATH=/app/server/tests --network offline-data-analyst_default \
  offline-data-analyst-backend:latest python -m unittest \
  test_m4_generalization \
  test_numeric_publication.NumericPublication.test_raw_plan_predicate_contract \
  test_numeric_publication.NumericPublication.test_file_numeric_predicates_match_sqlite_for_896_cases \
  test_shared_join_correctness.SharedJoinCorrectness.test_joined_numeric_predicates_match_exact_sqlite_contributing_rows -v
```

The inherited planner-budget check was run separately and still fails at 6,056 characters against 6,000:

```sh
docker run --rm -v "$PWD/server:/app/server" -w /app/server \
  -e PYTHONPATH=/app/server/tests --network offline-data-analyst_default \
  offline-data-analyst-backend:latest python -m unittest \
  test_planner_budget.PlannerBudget.test_compact_contract_keeps_semantic_boundaries -v
```

## Power and contention checks

No power controls were invoked. Before inference, `powerprofilesctl get` reported `performance`; `/sys/firmware/acpi/platform_profile` also reported `performance`, while `/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor` reported `powersave`. The laptop was therefore already in its performance platform profile; its per-CPU governor is a separate setting. During the sustained loaded portion, the sampled mean of per-core frequencies was about 1.66–1.86 GHz; transient sample means reached 3.25 GHz. Individual readings ranged from 1.1 to 3.76 GHz.

Before the request, `ollama ps` was empty and Ollama logs showed no recent generation calls. The existing V1 backend is configured for OpenRouter. One isolated backend container mounted this V2 checkout read-only and used a fresh port; only one `/api/generate` call appeared in the Ollama log during the test. No second evaluator or Ollama request overlapped it. The host was not otherwise idle: Docker Desktop's VM and browser processes were active. This is isolated at the Ollama request level, not a claim of a completely idle host.

## Frozen Dispatch run

Question, source fixture, context, model, and prompt contract were unchanged:

> Show yield by sector for 2025 with a chart.

The independent SQLite control remained:

```sql
SELECT r.receipt_id,t.sector,r.amount_eur
FROM receipts r JOIN settlements s USING(settlement_id)
JOIN territories t USING(territory_id)
WHERE s.settlement_year=2025 AND s.state='cleared'
ORDER BY r.receipt_id;
-- 101 North 80; 102 North 40; 105 South 60; 106 South 15

SELECT t.sector,SUM(r.amount_eur),group_concat(r.receipt_id)
FROM receipts r JOIN settlements s USING(settlement_id)
JOIN territories t USING(territory_id)
WHERE s.settlement_year=2025 AND s.state='cleared'
GROUP BY t.sector ORDER BY t.sector;
-- North 120 EUR (101,102); South 75 EUR (105,106)
```

Preflight exactly matched the previous frozen prompt size: 3,387 characters (1,410 contract, 2,301 catalog, 43 question), 1,370 input tokens against the 2,048 effective limit; it fit without truncation. The model was cold at request start (`ollama ps` empty after preflight). Local timestamps were 11:25:14.486 to 11:27:14.520 IST; the HTTP stream took 120.034 seconds and V2 recorded a 120.015-second timeout.

| Measure | Observation |
|---|---|
| Model | `qwen2.5-coder:7b`, CPU runner, context 4096 |
| Model calls / repairs | 1 / 0 |
| Model load | Ollama reported `llama-server started in 5.30 seconds` |
| Prompt processing | 512 tokens at 13.61 s; 1,024 at 28.91 s; sampler later reported all 1,370 input tokens. The exact end-of-prefill duration was not emitted as a separate final timing. |
| Generation | 214 tokens observed before cancellation; the last reported rate was 2.96 tokens/s (latest rolling sample 2.83 t/s). No completed response/token usage was returned to V2. |
| End-to-end | 120.034 s; timed out, no validated plan |
| Publication | No completed result/chart; saved-analysis list was `[]` |

The single inference was CPU-bound: Ollama reported 100% CPU in `ollama ps`; Docker sampled about 1,600–1,740% CPU for the Ollama container across the loaded interval (roughly 16–17 logical CPUs). The `api/generate` request ended with HTTP 500 when the V2 supervisor cancelled it at the deadline; this is the cancelled inference, not a second provider call or a schema-repair attempt.

The prior successful 300-second diagnostic produced a valid plan with 564 output tokens. At the current observed generation rate, 564 tokens alone would take about 190 seconds; after the observed cold load and prompt work, the 120-second target is not plausible on this run's throughput. This is an estimate using the prior output length, not a new completion measurement.

Because no plan completed, SQL verification of a published/reopened table and chart could not run. The live year-only follow-up is blocked. Controlled follow-up tests still pass in the deterministic suite.

## Runtime assessment and next test

No bounded application change is supported by this run: it had one model request and no repair or concurrent evaluator, yet still timed out. A single-flight limiter could protect shared Ollama from contention but would not improve this uncontended request and could add queue delay; it is not recommended as the M4 fix.

The measured candidate for an A/B is host CPU policy: the desktop's performance profile is active but the CPU governor reads `powersave`. No power setting was changed because authorization was not given. If authorized, compare the current setting with the CPU governor set to performance, using the exact fixture, question, planner contract, model/settings, and 120-second deadline. Measure cold load, prompt processing, sustained frequency, generation tokens/second, and completion; verify any result against the SQL above. Expected benefit is unproven and should be evaluated as higher sustained frequency/throughput. Calculation correctness risk is low because only CPU policy changes, while power use, fan noise, and thermals may rise. Keep this A/B separate from application changes.

## Raw evidence and result

Ignored request, deadline diagnostics, NDJSON stream, Ollama log, CPU/frequency samples, preflight, request payload, and SQL output are under:

`workspace/evaluations/m4-dispatch-year-type-2026-12-02/runtime/product-120-performance/isolated-uncontended-120/`

The temporary V2 backend container was removed after capture; the shared Ollama service was left running. No analysis/chart or follow-up was produced. **M4 remains incomplete** until the normal local chat request completes, its reopened report and chart match the receipt-level SQL control, and the live year-only follow-up succeeds.
