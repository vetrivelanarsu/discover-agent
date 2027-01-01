# Review page: task 11

Implemented on 2027-01-01. This task is implementation-owned in PLAN.md.
The page reviews persisted runs and records explicit human decisions. It does
not generate suggestions or change prompts, golden labels or machine verdicts.

## Components and data

`web/` contains React and React DOM, built with Vite. Playwright is a development
dependency for testing real browser interactions. Versions are pinned and the
npm lockfile is committed. No Python dependencies or schema migrations were added.

`review_app.py` uses the Python standard-library HTTP server and existing
psycopg/persistence functions. It serves only built frontend assets and these
JSON endpoints:

| Endpoint | Behavior |
| --- | --- |
| `GET /api/session` | Server editor label and per-process CSRF token. |
| `GET /api/runs` | Latest runs, with bounded `limit` and `offset` pagination. |
| `GET /api/runs/{run_id}` | Stored article/run snapshot, relevant link evidence and editor history. |
| `POST /api/runs/{run_id}/decisions` | Record a human action on an exact suggestion version. |

The article and link evidence come from the saved run, so later article changes
do not change what the editor sees. Current versions appear by default; older
versions remain visible in each card. Withdrawn versions have no accept/reject
controls. Historical decisions remain in the trace log; the existing CLI can
still record decisions on earlier non-withdrawn versions.

The trace includes stage outcomes, graph edges, execution events, per-attempt
usage, regeneration history and budget limits. Reported token totals are kept
separate from output allowances, with unknown usage explicitly identified.
The UI supports incomplete runs, missing source text, empty groups, an empty
queue and failed reads/writes. Desktop uses two columns; mobile stacks them.

## Decision delivery

Before sending a decision, the browser saves its UUID, run/version, action and
note in session storage. It waits for the matching event in the server response
before showing the new verdict. A retry reuses the original payload and UUID;
the existing database function makes this idempotent. Changing a judgment creates
a new event. Machine review status is never replaced with the editor judgment.

On reload, pending UUIDs are reconciled against the persisted log. If a write did
not commit, the editor can retry it; if only its acknowledgement was lost, the
already-recorded event resolves it without another write. Pending data lasts for
the browser tab's session. Closing the tab or clearing storage removes that local
recovery data; committed events remain in Postgres.

Duplicate clicks are blocked while an item is saving. Confirmed append-only
events are merged by UUID, so out-of-order responses cannot hide another saved
decision. Switching runs aborts stale reads and prevents a save response from
being applied to another run. Browser requests have a 20-second timeout;
connection and statement timeouts bound database work.

## Local access

The server binds only to `127.0.0.1`. Its startup `--editor` label identifies the
local operator; it is not a login or a verified identity. The API rejects an
editor label supplied by the browser. Public hosting and multi-user authentication
remain deployment work.

The server checks Host, Origin and cross-site request metadata, requires its
CSRF token for writes, and exposes no CORS access. Static paths are restricted
to the built assets; project source and `.env` are not served. React renders
article/model text as text, with a restrictive content security policy. Database
credentials stay server-side, responses are not cached and database exception
details are suppressed. POSTs require bounded JSON and a valid delivery UUID.

## Verification

- Production frontend build passed.
- Python suite: 224 passed; 14 optional isolated-Postgres tests skipped. This
  includes 14 new data/API tests. The skipped persistence tests passed in task 10.
- Chromium browser suite: 13 passed using synthetic in-memory fixtures, covering
  separate machine/editor outcomes, changed judgments, failed saves, lost
  acknowledgements, reload recovery, out-of-order responses, run switching,
  linked evidence, withdrawals, empty/error states, text escaping and mobile
  keyboard interaction. Desktop and mobile screenshots were visually inspected.
- A read-only Supabase connection verified the actual listing/detail queries
  against run `61005b359ad44b099720b6868946c36b`: one listed run, source available,
  five suggestion versions, incomplete status and zero editor decisions.

No Gemini calls or real editor decisions were made during verification. Browser
write tests use fixture storage; no Supabase data was changed. The prior live
pipeline and review-loop verification gaps remain as recorded in PLAN.md.
