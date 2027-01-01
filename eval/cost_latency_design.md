# Task 14: run cost and latency

The sequential and graph orchestrators now attach `metrics` to returned run
state. This includes UTC start/end timestamps, monotonic elapsed seconds and a
versioned cost estimate. No new dependency, agent framework, prompt change or
model request is needed for instrumentation or offline reporting.

## Timing boundary

`pipeline` timing starts immediately before the initial pipeline and finishes
after the review/regeneration loop. It includes article loading, retrieval,
request pacing, concurrent branches, validation and all regeneration rounds.
Graph elapsed time is measured once around execution; branch durations are not
added together. It excludes pricing-file loading, the caller's database/client
setup, JSON/database saves and rendering. Graph client factories invoked inside
the pipeline are within its measurement boundary.

Dry runs record preparation time with `dry_run: true`; they do not measure model
latency. A database connection failure before a pipeline can start records
`connection_setup` time. Handled pipeline failures still return measurements.
An abrupt process termination or unhandled exception cannot promise a final
snapshot. UTC labels can reflect system-clock adjustment; duration uses the
monotonic clock rather than subtracting those labels.

Old saved runs have `metrics: null` and no recoverable elapsed time. Offline
reporting leaves timing unknown instead of timing the replay and presenting it
as the original run's latency.

## Prices and billing declaration

`config/pricing_v1.json` is a checked-in standard text-price snapshot dated
2027-01-01. Google lists these USD rates per million tokens:

| Model | Input | Output, including thinking |
| --- | ---: | ---: |
| gemini-3.5-flash-lite | 0.30 | 2.50 |
| gemini-3.6-flash | 1.50 | 7.50 |

The Flash rates shown here apply starting 2027-01-01. Both listed models offer
free-tier text input/output. Sources checked for this task:
[Google pricing](https://aistudio.google.com/docs/pricing#gemini-3.5-flash-lite)
and [Flash pricing](https://aistudio.google.com/docs/pricing#gemini-3.6-flash).

The CLI defaults to `--billing-tier unknown`. A model name does not identify the
project's billing tier. `--billing-tier free` or `paid` is a caller declaration,
not billing verification. No billing settings are changed. Prices can be supplied
with `--pricing PATH`; invalid configuration stops before database/model work.

Each snapshot retains the source, date and exact model rates used. Unknown model
names remain unpriced; only the optional `models/` prefix is normalized. Rates
are not automatically refreshed or retroactively substituted for saved values.
A newer rate file requires an intentional configuration update.

## Estimation and missing data

For each admitted request:

`paid reference = (input tokens × input rate + output tokens × output rate) / 1,000,000`

Thinking output is included once. This application sends text-only requests
without model tools. When the total and prompt counts are available, output is
`total - prompt`; this allows an omitted thoughts counter without assuming that
thinking was free. Otherwise both candidate and thoughts counts are required.
Negative, inconsistent or missing counts leave that request unpriced. Google's
[usage metadata definition](https://aistudio.google.com/api-reference/generate-content#Resource:GenerateContentResponse)
describes these counters and what totals include.

The estimator uses every recorded model attempt, including failed requests and
regeneration. A failed or invalid response with reported usage can still be
priced. Failure with no returned usage remains unknown. Cancelled/unadmitted
work costs zero requests. Older files without attempts can use their stage
records only when those identify single requests; aggregated multi-request
records and ledger/count mismatches cannot produce a complete estimate.

The paid reference deliberately prices all prompt tokens as uncached. It is a
standard-rate comparison, not an invoice or an exact charge. Cache discounts,
caching storage, different service tiers, tool fees, embeddings, database/
hosting charges, taxes and credits are outside this text-generation estimate.
These limits also apply to the estimate when the caller declares a paid tier.

- `known_paid_reference_usd`: subtotal for requests with sufficient usage/rates.
- `paid_reference_usd`: total only when every request can be priced.
- `estimated_cost_usd`: the reference total for a declared paid tier, zero for a
  declared supported free tier with complete usage coverage, otherwise null.
- `known_cost_usd`: tier-based subtotal, or null if the tier is unknown.
- `priced_requests` / `unknown_requests`: coverage, including failed calls.
- `complete`: whether the tier-based total estimate is available.

A known subtotal of zero is not proof that an unknown request was free. With zero
requests, the API estimate is zero even if the tier/model is unknown. Request
limits, output allowances, pacing and the no-retry behavior are unchanged.

## Storage and UI

Metrics live in `RunState.metrics` and therefore in the existing
`agent_runs.state` JSONB snapshot. No SQL schema change or migration is required.
Immutable run saves compare a missing historical `metrics` field as null; all
other differences still reject an overwrite. Actual new metrics cannot replace
a previously persisted run under the same ID.

The CLI and React trace show duration, estimated cost, price date, billing
assumption and priced-request coverage. Historical time/cost display as not
recorded. Unknown totals remain visibly unknown alongside any known subtotal.

`uv run run_metrics.py RUN.json` reports saved metrics without regeneration or
DB access. A run with measurements uses its saved rates by default. Changing
only `--billing-tier` also preserves the saved rates. `--pricing` explicitly
re-estimates with another snapshot. Legacy files use the current configured
snapshot for a reference estimate, not a historical billing reconstruction.
`--output` writes a separate new report and refuses to overwrite existing files.

## Verification

- Twenty-one new Python tests cover thinking tokens, missing/inconsistent usage,
  failed calls, free/paid/unknown tiers, exact decimal arithmetic, graph and
  sequential timing, regeneration, dry runs, connection failure, old snapshots,
  immutable persistence and offline replay.
- The full Python suite passes: 292 passed, 19 optional Postgres tests skipped.
- Pylint passes and the React production build succeeds.
- All 18 browser checks pass, including unknown partial cost, explicitly declared
  free cost, mobile layout and historical runs without measurements. The new
  check passed after narrowing a test locator that initially matched both cost
  and per-attempt usage text; the other 17 checks passed in the full run.
- Replayed the owner's `graph-60-loop.json` offline. It has no recoverable timing;
  three of four requests can be priced at the current snapshot, with a known
  uncached paid reference of USD 0.00110780. The failed call leaves total cost
  unknown. Saved report: `eval/runs/task14-existing-run-metrics.json`.

No live Gemini, Supabase or ingestion requests were made. Live timing will be
recorded on the owner's next run; mocked timings validate measurement boundaries,
not production model performance. No dependencies or SQL migrations were added.
