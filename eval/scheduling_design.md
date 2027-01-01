# Daily ingestion and embedding: task 12

Implemented on 2027-01-01. The owner selected GitHub Actions at 09:00 India time.
The workflow uses `30 3 * * *` (03:30 UTC), plus a manual dispatch with an offline
dry run selected by default. No Mac scheduler is installed or required.

## Workflow and activation

`.github/workflows/refresh.yml` uses Python 3.12, uv 0.12.17 and `uv sync --frozen --no-dev`.
Its job has a 15-minute timeout, read-only repository permissions and a single
concurrency group with cancellation disabled. The refresh step alone receives
`DATABASE_URL` and `GEMINI_API_KEY` from repository Actions secrets. Missing
secrets fail before any live work. A dry run does not need them.

The workflow and documentation are ready to commit. Activation requires pushing
to the default branch and configuring those two secrets. No commits, pushes,
secret uploads, live workflow dispatches or production database writes were
performed during implementation. Remote execution remains unverified.

Owner follow-up: screenshots later confirmed the workflow was pushed to `main`
and a manual run successfully requested. The resulting job status was not shown.

GitHub schedules are best-effort and can be delayed or dropped under load. They
only run from the default branch; public repositories disable scheduled workflows
after 60 days without repository activity. The owner can disable this workflow
from its Actions menu to pause spending. These behaviors are documented in
[GitHub's schedule reference](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule).

## Work and limits

`scheduled_refresh.py` runs ingestion, then embedding, under one database lock.
Any ingestion failure stops the second stage. The runner emits sanitized JSON
and a nonzero exit code on failure, preserving already committed work.

The default invocation makes one feed fetch, scans at most 200 feed entries and
attempts at most ten article downloads. Existing URLs, unsupported media and
duplicate feed entries are skipped before downloading. Failed downloads consume
the attempt allowance. Source 429 errors stop the stage. Database errors stop
the stage; ordinary article errors may continue within the remaining allowance.

Embedding selects only missing vectors, oldest ID first, with a bounded query
of at most `min(max_articles, 10 * max_requests) + 1` rows. The extra row detects
remaining work without an unbounded backlog read. The report's remaining count
is a lower bound. Default limits are ten articles, one HTTP batch call and 20,000
submitted input characters; each input is at most 2,000 characters.

The existing representation stays unchanged: complete title, two newlines and
the first 1,500 body characters, using `gemini-embedding-001`,
`SEMANTIC_SIMILARITY`, 768 dimensions and unit normalization. An oversized title
fails preflight rather than silently changing this representation. Such an
article needs inspection before the queue can progress.

The SDK and application make no automatic embedding retries. Request-level
retry configuration overrides even a client configured to retry. Attempts and
characters are reserved before each call and retained on failure. API errors,
timeouts, malformed output and non-finite/zero vectors stop all further batches.
An empty queue opens no Gemini client. Larger explicit runs wait 20 seconds
between batches. Character guards are not token counts or project-wide quota
guarantees. A later scheduled invocation starts a fresh allowance; it can attempt
articles left by a previous failed invocation.

## Concurrency, commits and recovery

`refresh_support.job_database()` acquires a PostgreSQL transaction advisory
lock on a dedicated connection. A second connection performs the actual work,
allowing each article and embedding batch to commit independently. This avoids
session-lock assumptions when using transaction pooling. A competing scheduled
or standalone ingestion/embedding command skips before making source/model calls.
The lock is released when its transaction exits, including after an exception.

The job checks that the lock connection is alive before external work and before
writes. Unique article URLs provide insert idempotency. Embedding updates require
the vector still to be missing and the title/body to match the fetched snapshot.
If an article changes during a model call, its batch rolls back entirely. Earlier
committed batches remain available. A repeat invocation reads the remaining queue.
Manual cleanup/other scripts that do not use this lock are still subject to the
snapshot check, but this lock is not a project-wide model quota reservation.

`latest.json` is replaced atomically; an overlapping skipped job does not replace
the last execution report. A local log retains at most four files of roughly
1 MB each, using a file lock for rotation. GitHub uploads only this report/log,
with 14-day retention, and includes the report in its job summary even after
failure. These files contain counts and fixed error messages, not article text,
credentials or raw exceptions. A runner killed before reporting may have no
artifact; the workflow logs and exit status remain the available evidence.

## Verification

All 270 Python tests passed: 238 prior tests plus 27 maintenance unit/HTTP tests
and five new real-Postgres tests. Nineteen total integration tests ran against a
disposable localhost pgvector container, separate from Supabase.

Coverage includes bounded work, empty queues, character guards, exact SDK HTTP
attempt counts on 429/503/504, vector validation, earlier-batch preservation,
source-change rollback, lock exclusion/release, URL deduplication, ingestion
limits/failures, body-cleaning regression, safe errors, dry runs and report writes.
The workflow YAML parsed successfully. No runtime dependencies or migrations
were added. Live RSS/model behavior and remote Actions execution were not tested.
