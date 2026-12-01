# Offline Data Analyst V2

V2 is a general analyst for local tabular data. It uses the selected table's schema, declared relationships, observed category values, documented meanings, and user clarifications. A model resolves the question into a typed plan. The application executes supported calculations and checks result evidence before publishing tables, charts, and saved reports.

## From question to saved report

1. The catalog describes concrete tables, field types, and declared relationships. A bounded category summary gives the planner observed values from the selected table. A readable value can ground a filter. Opaque codes need a documented mapping or a clarification.
2. The planner specifies the source, grain, filters, measures, units, and presentation. Follow-up changes are checked against the successful saved specification. An unresolved choice retains its scope so the selected option can resume the calculation.
3. Typed operations verify the source and grain and produce evidence for publication. Charts use verified result values. Reopening loads the stored package and calculation details without another model request.

Dataset documentation supplies business definitions and units. Ambiguous definitions call for clarification before calculation. The executor binds units to exact source columns. Counts do not inherit measurement units. An undocumented unit or conversion needs explicit user authorization. The saved result records which inputs were documented and which unit or divisor the user authorized.

Fresh filters, date ranges, source switches, joins, ranking limits, and similar material scope choices require confirmation when V2 has only the model's draft. A structured chat client can provide an independent typed specification as `authorized_analysis`. V2 compares it with the resolved plan before executing. Follow-ups cannot change undeclared fields in a saved baseline. A scope confirmation displays the saved proposal and runs it via the project-scoped choice endpoint without another model call. Basic fresh questions still depend on model interpretation for their requested measure and grouping.

When a measure clarification contains saved choices, chat shows them again after reload. The selection sends the clarification and option IDs for the current project. The server revalidates the stored plan and checks that the clarification is still pending at publication. Choosing a button uses zero model calls. Typed replies retain their two-prompt limit.

## Reports and calculation boundaries

- Grouped totals, distinct counts, date and category filters, rankings, and chart-linked tables have been checked across different schemas.
- Calendar totals can group by one category column on one table. The report includes each category observed in scope, including a separate missing-category group, across the selected periods. Counts are zero for empty cells. Sums skip missing amounts and leave cells without usable amounts undefined. The chart pages through every category in groups of five. Category series use a chronological timeline, while the separate year-overlay view is available for ungrouped reports.
- Ungrouped calendar totals and year comparisons preserve the requested grain and scope. Comparison rates preserve their denominators and missing-date rules. Selected statistics and correlation results retain their calculation details and defined units.
- Safe many-to-one aggregates and per-entity reports have been checked against independent SQL. Per-entity reports retain parents with no child records and distinguish that situation from matching records with missing amounts.

The staged entity comparison supports averaging observations at an entity key before comparison and equal-entity weighting. The per-entity report verifies one unique parent row per key, sums each child separately, and attaches those totals to the parent rows. It supports direct, single-column relationships within one SQLite database and one sum per child. The plan specifies separate policies for no matches and for missing amounts. General multi-hop workflows, arbitrary pre-aggregation compositions, and cross-database joins remain outside this contract. Ordinary joined aggregation checks for duplicated contributing rows.

Checked arithmetic retains integer values within the signed 64-bit calculation range. Real arithmetic uses finite binary64 values and refuses operands that would lose integer precision. Exact integer outputs outside the browser's safe range stop before publication. Missing values and empty periods follow their operation's declared policy.

A per-entity report can add one derived value after attaching the staged totals. Use `derived: {label, operation, left, right}` with `add` or `subtract` and two exact parent-value or child-sum labels. Both operands need the same established unit. A known zero remains zero, and either undefined operand makes the derived result undefined. The saved package records the formula and both source inputs. A requested bar chart reads the derived output from that same table.

## Result presentation and saved ranking expansion

Compact verified values and statistics appear in chat, and their saved reports remain available in the library. Grouped results, trends, and chart-led reports open in the result workspace. Chart-led reports open to the chart unless a table was requested. Inline tables and disabling charts are separate choices.

A saved typed grouped aggregation with a sort and limit can be expanded into a separate saved report. Expansion changes only the typed limit and must reproduce the original rows in the same order. It uses zero model calls. Table pagination and chart display limits remain independent. The source version includes file contents, file identity, and the catalog metadata for every participating table. A changed source, missing evidence, or SQLite write-ahead logging prevents expansion. Run a fresh ranking on the current data in those cases. Older reports still reopen.

Ordinary joins resolve one complete SQLite foreign key for each edge, including ordered composite keys, and read the live definition, source rows, and joined rows in the same snapshot. Each verified output records eligibility and contribution separately. By default, dropping any unaccounted eligible source rows stops the report. A plan can explicitly declare `source.population: {grain_table, mode: matched_only}` and then reports unmatched rows under source-local filters. Staged reports provide retention where supported. Joined calendar counts need an explicit grain unless every joined grain is equivalent. Grouped calendar joins, composite staged keys, and custom Python joins remain unsupported. Custom execution and its verification require a bound single-source snapshot. The Olist importer guard remains an additional check.

## Verification and providers

The reusable tests use synthetic data and supplied plans to verify execution, publication, and saved-report reopening. Earlier isolated OpenRouter evaluations also exercised live planning across unfamiliar schemas, observed-category filters, opaque-code clarification, invoice rollups, and scoped follow-ups. These checks establish hosted behavior for the tested cases. Local Ollama inference has its own prompt-budget check, and its accuracy and latency for those cases still need a separate evaluation.

## Local runtime

Create `datasets/` for local input files and `workspace/` for profiles and saved reports. Add CSV, JSON, or SQLite inputs before starting the stack. The dashboard can upload project SQLite databases and attach context; database-scoped chat remains an explicit preview toggle, while ordinary chat still uses a concrete selected table.

Run `docker compose up --build -d` to start the stack. The frontend defaults to `http://localhost:3002` and the API docs to `http://localhost:8002/docs`. V2 retains the `/api/v1` route prefix. In the dashboard, upload a project SQLite database in Datasets, attach or replace its context JSON, then enable Database-scoped analysis and choose that upload. This preview is off by default and does not require or inherit a browsed table. Provision the default local model with `docker compose exec ollama ollama pull qwen2.5-coder:7b` before making local requests. For optional hosted inference, configure `LLM_PROVIDER`, `OPENROUTER_MODEL`, and `OPENROUTER_API_KEY` in your private environment.

Run frontend checks with `node --test client/tests/*.test.mjs`. With backend dependencies available, run `PYTHONPATH=.:tests python -m unittest discover -s tests` from `server/`. These checks create their own data and require no model connection.
