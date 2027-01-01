# Run persistence and editor decisions: task 10

Implemented on 2026-12-31. Task 10 is implementation-owned in PLAN.md. This work
adds storage and explicit human decision recording; editorial rules, prompts,
golden labels, request limits and regeneration behavior are unchanged.

## Schema

Migration `sql/003_persist_runs_and_decisions.sql` creates three tables in one
transaction, after migrations 001 and 002:

| Table | Identity | Stored data |
| --- | --- | --- |
| `agent_runs` | `run_id` | Terminal state, full typed JSON snapshot, article identifiers, model/executor, request counts, reported usage and completeness flags, configured output allowance, persistence timestamp. |
| `agent_suggestions` | `(run_id, version_id)` | Every item version, lineage and parent, value, machine verdict/reviewer/reasons, withdrawal, current/final-accepted flags. |
| `editor_decisions` | UUID `decision_id` | Exact run/version, human accept/reject action, editor label, optional note, database timestamp and event sequence. |

Suggestion parents and editor decisions use composite foreign keys so references
cannot cross run boundaries. One lineage can have only one current version.
Parent foreign keys are deferred until commit so historical versions need not
arrive in parent-first order. Python also validates parent lineage and attempt
continuity before writing any rows.

`requested_article_id` is retained even if the source article could not be
loaded. `article_id` is a nullable foreign key to a currently stored article;
deleting that article clears the foreign key while preserving the run snapshot.
Saving a failed load never creates an article row.

Row-level security is enabled without browser policies. The Python commands use
the backend `DATABASE_URL`; no credentials are exposed to a browser. Task 11 now
provides a local review UI with a server-configured editor label; public access
and authenticated multi-user identity remain deployment work. `persisted_at` records storage time, not an
invented generation start time. Detailed latency and monetary cost remain task 14.

## Writes and recovery

`persistence.py` exposes plain functions for checking storage, saving a run,
loading it, recording an editor decision and reading decision history. A run
and all its suggestion rows are inserted in one transaction. A failed item
insert rolls back the entire save. The functions also work inside an existing
transaction using psycopg savepoints, leaving the outer commit to their caller.

Repeated imports of the same normalized snapshot are no-ops, including concurrent
imports. A reused run ID with different content raises a conflict and never
overwrites the earlier snapshot or its decisions. Older `run_v1` files without
the task-9 ledger are normalized locally from existing outputs and review
decisions; this does not call a model or infer editorial acceptance. Plans and
running states cannot be imported as terminal runs.

The orchestrator's opt-in `--persist` checks for the required schema before
opening a model client. After generation, it saves local JSON first, then saves
the complete or incomplete run to Postgres. Database failure preserves the JSON
and returns a nonzero exit status. File failure still allows the requested
database save, but remains a nonzero command result. Neither failure causes
another generation request or changes the recorded generation outcome.

`--persist` cannot be combined with `--dry-run`. Existing commands retain their
local JSON behavior until persistence is explicitly enabled. Standalone agents
also retain their existing behavior.

## Human decisions

Machine accept/reject outcomes are stored with each suggestion version. Human
actions are separate, append-only events. Editors may decide on an accepted,
rejected or unreviewed version, including a historical version. A withdrawn
version has no content to decide on; its earlier non-null version remains
available. A decision never rewrites the machine verdict, text, current version,
golden labels or machine `final_accepted_ids`.

Every new human judgment gets a fresh UUID. Reusing a UUID with exactly the same
payload is an idempotent delivery retry. Reusing it with different content is
rejected. A database trigger also rejects UPDATE and DELETE on decision rows;
changing a judgment requires a new event. An ordered event sequence provides
deterministic history and the latest recorded judgment per version.

The CLI prints the decision UUID before attempting the database write. If the
connection fails with an uncertain commit outcome, the operator can retry with
that same `--decision-id`. The required editor label is audit metadata for this
local CLI, not authentication. The local review backend similarly assigns its
startup label server-side. A future public backend must derive identity from
its authenticated user rather than trusting a browser-supplied label.

## Commands

Apply migration 003 once to the configured database:

```bash
uv run persistence.py migrate
```

Import the owner's saved failed run without rerunning any model stages:

```bash
uv run persistence.py save eval/runs/graph-60-loop.json
uv run persistence.py show 61005b359ad44b099720b6868946c36b
```

The `show` command lists current version IDs, their content, machine status and
latest human decision. `show RUN_ID --output PATH` exports the stored run state.
After reviewing an actual suggestion, record a decision with:

```bash
uv run persistence.py decide RUN_ID VERSION_ID accept --editor YOUR_NAME --note "Your reason"
```

Use `reject` for rejection. A changed judgment uses a new decision ID; use
`--decision-id UUID` only for redelivery of the same event. No human decisions
were made for the owner's saved suggestions during this task.

For future model runs, add `--persist` to either executor's command. The same
Gemini request and output budgets continue to apply.

## Verification

All 224 tests pass: 191 existing tests, 19 persistence/CLI tests and 14 real
Postgres integration tests. The latter ran against an isolated local container
using an already cached pgvector image. Migrations 001, 002 and 003 applied
successfully there; no dependencies were installed.

Verification covers complete/incomplete roundtrips, unknown usage, all suggestion
versions and code reasons, deferred parent constraints, rollback after a partial
insert, concurrent identical imports, conflicting run IDs, missing articles,
decision delivery idempotency, changed judgments, SQL rejection of decision
updates/deletes, exact run/version foreign keys, current-version uniqueness,
row security, schema preflight before model spending and JSON/database failures.

The owner's actual `eval/runs/graph-60-loop.json` was imported into the disposable
database twice through the CLI. The second import was a no-op. Loading it
reproduced the saved state exactly: five unreviewed suggestions, incomplete
usage indicators and no editor decisions. This verification made no model calls.

The temporary test container was stopped and removed after verification; it was
separate from the configured Supabase database. To run the integration tests
again, set `DISCOVER_TEST_DATABASE_URL` to an isolated localhost database
named `discover_agent_task10`; the tests refuse other hosts/database names.
The ordinary suite skips these 14 tests when that variable is absent.

## Owner's Supabase migration and import

The owner's subsequent terminal output confirms that `persistence.py migrate`
applied migration 003 and `persistence.py save eval/runs/graph-60-loop.json`
saved run `61005b359ad44b099720b6868946c36b` with five suggestion versions to
the configured Supabase database. These commands do not invoke Gemini. This
records the owner's successful execution; no additional remote database query
was made while updating these notes. No editor decisions were recorded by
these commands, and the saved suggestions retain their unreviewed status.
