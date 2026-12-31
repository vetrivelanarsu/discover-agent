# Graph executor design and implementation for task 8

The owner approved this design before implementation on 2026-12-31. It builds
on the approved task 7 flow and keeps the existing editorial rules and agent
prompts. The implementation is in `graph_executor.py`, `graph_budget.py` and
`graph_pipeline.py`, with integration through `orchestrate.py`.

## Graph

```mermaid
flowchart TD
    A[Load article and available link evidence] --> B[Classify article]
    B --> H[Headline Writer]
    B --> T[Tagger]
    B -->|Embedding available| L[Link Researcher]
    B -->|No embedding| S[Mark links skipped]
    H --> J[Join branch results]
    T --> J
    L --> J
    S --> J
    J -->|Branches succeeded and eligible items exist| R[Reviewer]
    J -->|Branches succeeded and no eligible items| E[Complete empty review locally]
    J -->|A branch failed| U[Leave suggestions unreviewed]
    R --> O[Save run state]
    E --> O
    U --> O
```

The three generator branches may overlap after successful classification.
All four article formats use the same generator set. Conditional edges handle
embedding availability, eligible review items and failures. Article-type-specific
editorial routes can be designed separately when there is a reason to add them.

The join waits for every selected branch to finish or be explicitly skipped.
It merges results once and assembles one review input. Missing embeddings retain
task 7's behavior: review the available suggestions but mark the overall run
incomplete. Empty retrieval is a successful empty link result, not a failure.

## Executor and state

- Implement a small graph executor with plain Python and the standard library.
  Validate node identifiers, dependencies and cycles before executing anything.
- Represent nodes and conditional edges explicitly. Keep this task's graph
  acyclic; regeneration loops remain task 9.
- Run independent generator branches with up to three worker threads. Classifier
  execution precedes the branches, and model review follows the join.
- Read database evidence before starting parallel model work. Workers receive
  source/evidence snapshots and return results without writing shared RunState.
- Merge outputs, stage statuses, errors and trace events in the controlling
  thread. Completion order may vary; review input order remains headlines, tags,
  then links. Each branch appears once in the saved result.
- Give model workers their own client instances. Client creation does not itself
  make a generation request. No database connection is shared among model workers.
- Preserve earlier code rejections, safe classifier failure diagnostics and
  unknown token-usage indicators. Add execution-mode and graph-node trace metadata
  without removing existing run fields.

## Quota and failures

Keep the existing maximum of five model attempts per complete run and the
20-second spacing between request starts. Parallel execution permits overlap
only when an earlier request is still running; it does not remove request pacing.
Keep the combined configured output ceiling of 4,096 tokens, with input tokens
additional. Keep all existing per-agent input and output limits.

Use a synchronized budget for graph execution. Reservation, pacing and the
stop signal must work across threads. Each branch also needs its own request
counter, because subtracting a shared counter before and after a parallel call
would incorrectly include other branches' requests. Enforce one attempt per
model node, including the Link Researcher with fallback disabled.

On a quota/service error, timeout or invalid response, close the request gate
and wake waiting branches so they cannot start a new request. Requests already
admitted may still complete and consume tokens; retain their outputs and usage.
Wait for them to settle, join the available results, skip model review and save
an incomplete run. Failure handling adds no retries, fallback models or replacement
generation. An incomplete result never implies that unreviewed suggestions passed.

## CLI and verification

Preserve sequential execution as the CLI default. Enable the new executor with
an explicit option so its behavior can be compared with the existing runner.

```bash
uv run orchestrate.py 60 --executor graph --dry-run
uv run orchestrate.py 60 --executor graph --output eval/runs/graph-60.json
```

A graph dry run shows nodes, conditional routes and request ceilings without
model generation. It reports conditions requiring model results as unresolved.
The existing request-budget preflight and incomplete-result exit status remain.

Test offline with deterministic synchronization and mocked clients. Cover actual
branch overlap, conditional skips, joining exactly once, no review before branch
completion, safe shared-state merging, per-stage request counts, pacing, budget
exhaustion, cancellation of waiting requests, preservation of already admitted
work and invalid graph definitions. Re-run the existing agent and sequential
pipeline tests. No live model requests are needed to verify graph mechanics.

No new dependencies or agent frameworks are added. Task 9 owns regeneration,
task 10 owns database run persistence, and task 14 owns detailed cost/latency
measurement. Classifier v2 has since passed a separate standalone live check.
Live verification of the complete pipeline remains pending.

## Implementation and verification

The executor represents nodes and edges as small immutable dataclasses. It
validates identifiers, edge references, duplicate edges and cycles before any
node runs. A node becomes eligible only after all parents have terminal outcomes.
At least one incoming edge must then be enabled. Ordinary edges require a
completed source; explicit cleanup edges allow the join and finish steps to
collect failed or skipped work. The implementation uses `ThreadPoolExecutor`
with three workers for the generator branches. Controller callbacks handle
state updates, edge decisions and trace recording.

Graph-mode loading fetches the source and candidate link evidence before model
work. Each model node owns a separate client context, and workers receive copied
evidence rather than a database connection or writable RunState. A single join
assembles the eligible suggestions once. The chosen outgoing review route is
fixed at that point, so a later Reviewer failure cannot activate the empty-review
route and overwrite its status or usage.

`GraphRequestBudget` uses a condition variable to protect reservation and pacing.
Waiting releases the lock. The stop signal wakes waiting workers immediately.
`StageRequestBudget` presents each existing agent with one request allowance and
a local counter, while the shared budget counts all admitted attempts. Separate
stage views are scoped to the run id. Preflight checks remaining budget capacity,
and run totals exclude any earlier usage of a caller-supplied shared budget.

Workers close the request gate when model work fails, before the controller
collects their future. Already admitted calls are allowed to settle and their
outputs remain available. Cancelled workers use no request slot. An incomplete
Reviewer result retains its per-item status and token usage. A failed finish
node also results in an incomplete run with completed outputs preserved.

Run-state metadata adds an execution mode, graph node statuses, conditional
edge decisions and graph events. These fields have defaults so existing
`run_v1` JSON remains readable. The existing stage trace stays available.
Inactive routes record zero requests, including an empty-review route that
was skipped after an actual model review.

All 160 tests pass: the existing 134 plus 10 executor/budget tests and 16 graph
pipeline/CLI tests. Tests use the actual agent functions and SDK with mocked HTTP
transport, including client retry settings of five to confirm that per-request
controls prevent additional attempts. No test calls external services.

The concurrency checks use barriers, events and a controlled clock rather than
assuming worker completion order. They demonstrate simultaneous generator HTTP
calls, a join that runs exactly once after all branches settle, controller-only
state updates and database access, distinct closed client contexts, exact
per-stage accounting, atomic request caps and paced cancellation. Further checks
cover conditional skips, empty review without a client, safe classifier diagnostics,
preserved admitted work after 429/503/504/timeouts, a failed Reviewer route,
insufficient budget before generation, state serialization and finalization errors.

Task 8 used zero live model requests. Sequential mode remains the CLI default.
The implementation adds no dependencies, changes no editorial prompts and
does not add regeneration loops. The owner's later classifier-v2 run returned
`standard` for article 60 in one request using 706 reported tokens, recorded in
`eval/runs/classification-60-v2.json`. A complete live graph run remains unverified.

## Owner's live graph attempt

The owner ran the graph for article 60 with a five-request limit and saved the
result to `eval/runs/graph-60.json`. Inspection of run
`edbe0cddeda742ddae43274b8801018f` confirmed that source loading completed, then
`gemini-3.5-flash-lite` returned HTTP 503 during classification. This is an API
service failure, separate from the earlier explanation-length validation issue.

The run stopped after exactly one generation attempt. Headlines, tags, links
and model review were skipped. The local join, unreviewed route and finish node
completed, preserving an overall incomplete run. Stage request counts and the
graph trace both total one. No retry or fallback was used.

The classifier stage has null token counts and every aggregate usage-completeness
flag is false. The displayed reported total of zero means that no usage was
reported, not that the request consumed zero tokens. No additional model calls
were made while inspecting and recording this result.

This live attempt confirms the stop-and-save path after an initial API failure.
It does not verify live parallel generation or model review. A successful
complete graph run remains pending.
