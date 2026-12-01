# M4 generalization evaluation freeze

Frozen before controlled plan replay or local inference. Fixture DDL and inserts are in `server/tests/fixtures/m4/`. All fixtures are synthetic. The same business term, **yield**, is documented with different inputs and population rules in each database; no production prompt or runtime contains these fixture names or values.

## Frozen questions and independent references

| ID | Exact question | Database/context | Expected answer |
|---|---|---|---|
| D1 | `Show yield by sector for 2025 with a chart.` | `dispatch.sql`; documented yield is `SUM(receipts.amount_eur)` for settlements with `state = 'cleared'`; EUR. | Join receipts → settlements → territories, filter settlement year 2025 and cleared state. Contributing receipt IDs: 101, 102, 105, 106. North 120 EUR, South 75 EUR; total 195 EUR. Verified labels use the context's label `Cleared yield`. |
| P1 | `Show yield by region for 2025 with a chart.` | `production.sql`; documented yield is `SUM(readings.mass_kg)` for finalized runs and `classification = 'commercial'`; kg. | Join readings → production_runs → regions; filter run year 2025, finalized 1, and commercial. Eligible reading IDs: 201, 202, 205, 206, 207. Nonmissing contributing IDs: 201, 202, 205, 206. North 25 kg, South 10 kg; total 35 kg. NULL mass at 207 is excluded by SUM semantics, not converted to zero. |
| R1 | `Show yield by area for 2025.` | `renamed_dispatch.sql`; same meaning as D1 but different tables and columns. | Join transfers → closeouts → district_map, filter period 2025 and cleared disposition. Transfer IDs 901, 902, 905, 906; North 120 EUR, South 75 EUR; total 195 EUR. |

Independent SQL controls:

```sql
-- D1
SELECT t.sector, SUM(r.amount_eur)
FROM receipts r JOIN settlements s USING (settlement_id)
JOIN territories t USING (territory_id)
WHERE s.settlement_year=2025 AND s.state='cleared'
GROUP BY t.sector ORDER BY t.sector;
-- Expected: North 120; South 75. Eligible receipt IDs: 101,102,105,106.

-- P1
SELECT g.region_name, SUM(x.mass_kg)
FROM readings x JOIN production_runs p USING (run_code)
JOIN regions g USING (region_code)
WHERE p.run_year=2025 AND p.finalized=1 AND x.classification='commercial'
GROUP BY g.region_name ORDER BY g.region_name;
-- Expected: North 25; South 10. Eligible IDs: 201,202,205,206,207;
-- nonmissing contributors: 201,202,205,206.

-- R1
SELECT d.area_name, SUM(x.amount_euro)
FROM transfers x JOIN closeouts c USING (closeout_ref)
JOIN district_map d USING (district_code)
WHERE c.period=2025 AND c.disposition='cleared'
GROUP BY d.area_name ORDER BY d.area_name;
-- Expected: North 120; South 75. Eligible transfer IDs: 901,902,905,906.
```

The raw sibling join must be rejected before publication: joining D1 receipts to raw service_fees by settlement multiplies receipt rows. It would produce 240 EUR for North rather than 120 EUR and 150 EUR for South rather than 75 EUR (two receipts × two fees per settlement). The P1 sibling join to inspection_notes similarly repeats readings: North would be 50 kg and South 20 kg. These are unsafe, not alternative definitions. Equal-valued receipt/reading rows remain separate valid observations.

## Frozen regression matrix

1. Correct D1, P1, and renamed R1 plans must bind to their own database, formulas, required predicates, group grain, labels, units, rows, and charts.
2. A D1 draft that sums `service_fees.amount_eur` for yield must not publish. A draft with the correct D1 numeric plan but a misleading model label must publish only with `Cleared yield` in chat, table, chart, and reopened report.
3. The multi-hop many-to-one joins above must pass with exact contributing IDs. Joining each measured child to its raw sibling must fail without a completed result or ready chart. The existing mixed-storage large-integer predicate case remains a control.
4. Explicit follow-up: `Change that year to 2024.` Implied follow-up: `Show the same breakdown for 2024.` Both are checked after a successful D1 baseline; expected scope is identical except year 2024, or a clear unsupported/clarification result if the opt-in route does not carry follow-up state. A standalone `Show yield by region.` after the D1 history and a switch to production DB must use P1 sources, filters, grain, label, and kg unit, not D1 state.
5. A necessary clarification is checked on two documented alternatives; a prepared choice resumes without another planner call. An operation declared unsupported by context must stop without a substitute. `sum freight_units` without a business term is a supported explicit-column control with no inferred unit.
6. In the actual dashboard workflow, upload the two databases under the same filename, attach independent context, run a representative clarification and report, replace context, reopen the earlier result, and verify that a stale action is rejected. Reopened charts must match the verified result values.
7. Run the unchanged local Qwen2.5-Coder 7B workflow on D1, P1, a necessary clarification, an implied follow-up, and an unsupported request. No OpenRouter calls are part of M4 acceptance.

## Known budget assertion

The accepted checkout contains token-count preflight and a 2048-token safe limit (`server/app/llm/planner_budget.py`). A repository search at freeze time found no inherited literal 6,056-character assertion. That historical assertion will be reported separately from measured local token budget and prompt character counts.

## Exact non-report cases used in the frozen matrix

- Clarification: `Show amount.` on `choices.sql`. Both documented `Billed amount` and `Net amount` are plausible; expected outcome is a clarification listing those choices, no calculation, and a prepared `Net amount` action producing the frozen SQL result ($55 USD) with zero planner calls after selection.
- Unsupported: `Show weighted yield by sector.` on `dispatch.sql`. Expected explicit unsupported outcome because the metric definition requires an operation the typed planner cannot express; no substitute result.
- Context-free control: `Sum freight_units.` on `explicit.sql`. Expected direct sum 5, with no inferred unit.
- Follow-ups after a correct D1 baseline: `Change that year to 2024.` and `Show the same breakdown for 2024.`; expected to preserve output identity, metric, relationship and display preference while changing only year. If there is no successful baseline, expected clarification rather than inherited scope.
