# Discover Agent

Discover Agent is a personal learning project for building a multi-agent news
workflow from first principles. The finished system will suggest headlines,
tags, and relevant internal links for news articles.

The project intentionally does not use an agent framework. Retrieval, agent
loops, and graph execution will be implemented directly in Python.

## Current status

The project currently includes:

- A Postgres `articles` table with pgvector enabled
- A BBC Business RSS ingestion script
- Article text and author extraction with Trafilatura
- Idempotent inserts, allowing ingestion to be run repeatedly
- A Headline Writer with structured output and deterministic checks
- Transactional run/suggestion persistence and append-only editor decisions
- A local React review page for saved runs, editor decisions and execution traces

## Stack

- Python 3.12 and [uv](https://docs.astral.sh/uv/)
- Postgres with pgvector on Supabase
- Gemini through `google-genai`
- psycopg 3 for database access
- Pydantic for structured schemas
- React and Vite for the review page; Playwright for browser tests

## Setup

Install the project dependencies:

```bash
uv sync
```

Create a `.env` file in the project root:

```dotenv
DATABASE_URL=your_supabase_postgres_connection_string
GEMINI_API_KEY=your_gemini_api_key
```

The `.env` file is ignored by Git. Do not commit credentials.

## Database

Apply the numbered SQL migrations in order. The initial migration is:

```text
sql/001_create_articles.sql
```

It creates the `articles` table:

```text
articles(id, url, title, section, author, published_at, body, fetched_at)
```

Check the database connection with:

```bash
uv run check_db.py
```

## Ingest articles

Run the BBC Business ingestion script:

```bash
uv run ingest.py
```

The script reads the BBC Business RSS feed, downloads each article, extracts
clean body text, and inserts new articles into Postgres. It strips URL query
strings, ignores unsupported media pages and bodies shorter than 500
characters, and skips URLs already stored in the database.

The script prints a JSON summary of inserted, skipped, short and failed articles.
It now defaults to ten article download attempts, including failed downloads;
existing URLs and unsupported pages do not spend that allowance. Raise it
explicitly with `--max-articles 20`. Individual article errors can continue within
the limit, while a source 429 or database failure stops ingestion. Any failure
returns a nonzero exit code. Scheduled runs and manual ingestion/embedding share
the database lock described below.

## Link reranking and quota limits

The default model is `gemini-3.5-flash-lite`. The fallback is
`gemini-3.6-flash`. Both offer free-tier text input and output under Google's
[pricing](https://aistudio.google.com/docs/pricing). Model selection does not
change your project's billing tier. A paid project can incur charges for these
models. Actual quotas are shown in
[AI Studio](https://aistudio.google.com/rate-limit).

The reranker uses minimal thinking for these two models, a 2,048-token output
cap, and a 16,000-character prompt limit. The character limit is an input size
guard and does not measure tokens. It still retrieves 15 candidates and sends
the source's first 1,500 characters and each candidate's first 400 characters.
Each response records the token usage returned by the API.

There are no automatic SDK or application retries. A 429 error stops the run
immediately. A 503 or 504 can trigger one fallback request if budget remains.
Requests sharing an evaluation budget start at least 20 seconds apart. This
spacing applies within that process and does not guarantee quota availability
when other scripts use the same project.

Evaluate one case with a hard limit of one generation request, including any
fallback attempt.

```bash
uv run eval_links.py --article-id 57 --runs 1 --max-requests 1
```

The default evaluation budget is three generation requests across all cases and
runs. Larger evaluations require an explicit `--max-requests` value. If a run
stops early, completed assessments are saved in an incomplete JSON file for
inspection. Complete evaluations can be replayed without API calls.

```bash
uv run eval_links.py --replay eval/runs/<saved-run>.json
```

Replay uses the golden labels stored in the saved file. Add
`--use-current-cases` to score those same saved assessments against the current
`eval/link_cases.json`. Both modes use the current deterministic selector and
leave the saved file untouched.

```bash
uv run eval_links.py --replay eval/runs/<saved-run>.json --use-current-cases
```

Golden cases may contain `should_link_one_of` groups. Each group represents one
required link that any member can fulfil. Case 57 requires articles 59 and 58
plus either 9 or 15. Returning both alternatives earns one point for that group.
The reasoning and offline comparison are in [the case 57 review](eval/case57_review.md).

The golden set contains ten editorially approved cases, including two that
require no links. The [expansion review](eval/golden_set_review.md) records
their rationale and retrieval checks. The three-request default budget remains
in place, so evaluate individual cases to conserve quota. The seven additions
have been checked offline and have not yet been scored by a live model.

`uv run list_models.py` lists model metadata without generating text. The list
indicates API visibility, while a generation request checks service availability.
It does not report billing tier or remaining quota.

The single case-57 check on 2026-12-31 succeeded with Flash-Lite using 2,591 input
tokens and 830 output tokens. The fallback was listed but was not generation-tested.
These limits apply to reranking and link evaluation. Task 12 adds separate
embedding limits and removes embedding retries, as described below.

## Headline Writer

Generate three headline candidates for a stored article and save the checked
result for later review.

```bash
uv run headlines.py 60 --output eval/runs/headlines-60-v1.json
```

The [versioned prompt](prompts/headline_v1.txt) asks for three distinct English
headlines of at most 90 characters, including spaces and punctuation. It asks
for sentence case, neutral news language, and preservation of attribution and
uncertainty. The model must use only the supplied article evidence.

The Pydantic schema checks that the response contains exactly three text
fields. Plain Python checks then reject empty or overlong headlines, duplicates,
all-capital headlines, emoji, exclamation marks, malformed spacing, invisible
formatting, common Markdown/list prefixes and a small list of clickbait phrases.
Length uses Python's Unicode character count. Suggestions are never silently
shortened or rewritten. The result separates `ready_for_review` from `rejected`,
with a reason for each rejection. Fewer than three may pass, including zero.

These checks do not verify facts, English fluency, attribution, all sentence-case
errors, or every form of clickbait. Those require editorial review and the later
Reviewer task. Passing a code check does not approve a headline for publication.

The input includes the title and up to 12,000 characters of the body. Longer
bodies are flagged with `body_truncated` in the prompt and saved result. Empty
bodies and rendered prompts over 16,000 characters are rejected before a model
request. Articles do not need embeddings for headline generation.

Each invocation makes at most one generation request, with a 512-token output
cap and minimal thinking for the configured Flash models. SDK retries are
disabled. A 429, 503 or 504 stops the invocation. Another model can be selected
explicitly with `--model`, and doing so consumes a new request.

```bash
uv run headlines.py 60 --model gemini-3.6-flash --output eval/runs/headlines-60-v1.json
```

The default remains `gemini-3.5-flash-lite`. The verification used two invocations.
Flash-Lite returned 503, then an explicit Flash 3.6 invocation succeeded with
624 input tokens and 103 output tokens. All three suggestions passed the code
checks. The [implementation review](eval/headline_writer_review.md) records
the result and limitations.

## Tagger

Suggest up to three topic tags for a stored article and save the checked result.

```bash
uv run tagger.py 60 --output eval/runs/tags-60-v1.json
```

The [versioned vocabulary](prompts/tag_vocabulary_v1.json) defines 18 allowed
tags. The [Tagger prompt](prompts/tagger_v1.txt) asks the model to choose the most
relevant tags for substantial subjects, avoid redundant broad tags, and return
an empty list when none fit. It must not fill unused slots just to reach three.

Pydantic checks that the response contains zero to three strings. Plain Python
checks then reject unknown keys and repeated tags, retaining each rejected
value and its reason. Matching is exact, so spelling, case and whitespace are
never silently corrected. Valid suggestions preserve the model's relevance
order in `ready_for_review`. These checks enforce vocabulary membership and
uniqueness; relevance still needs editorial review and the later Reviewer.

Each invocation makes at most one generation request with a 256-token output
cap. SDK retries and automatic fallback are disabled, including on 429, 503,
504, timeout or invalid output. The default is `gemini-3.5-flash-lite`. An
explicit model choice is available for a separate invocation.

```bash
uv run tagger.py 60 --model gemini-3.6-flash --output eval/runs/tags-60-v1.json
```

The configured Flash models use minimal thinking. As with headlines, the input
contains the title and at most 12,000 body characters, with truncation flagged
in the prompt and result. The entire rendered prompt, including vocabulary
definitions and JSON escaping, must fit the 16,000-character input guard.
These character limits are not exact token budgets. Missing articles, empty
bodies and oversized prompts fail before generation. No embedding is required.

Saved JSON includes model, prompt and vocabulary versions, input truncation,
request count, returned token usage, tags awaiting review and rejected tags.
The standalone script only reads the database. Orchestrated runs can also use
the persistence commands below. See the
[implementation review](eval/tagger_review.md) for verification results.

## Reviewer

Review existing suggestions against the source article and the linked articles.
The [approved policy](eval/reviewer_design.md) and
[versioned prompt](prompts/reviewer_v1.txt) cover headlines, tags and links.

```bash
uv run reviewer.py eval/reviewer_example.json --output eval/runs/review-60-v1.json
```

The example contains manually prepared suggestions for article 60, including
an intentionally unsupported headline that changes a proposal into an approval.
It is an integration example, not an editorial golden set. Replace its contents
with your own suggestions when reviewing other articles.

The input JSON requires `article_id`. The optional `headlines`, `tags` and
`links` arrays each allow zero to three items. Headlines use objects with a
`text` field, tags use strings, and links require `id`, `classification` and
`usefulness` fields. The format is shown in [the example](eval/reviewer_example.json).
To assemble input from existing results, copy `HeadlineResult.ready_for_review`
to `headlines`, `TagResult.ready_for_review` to `tags`, and the selected links
from `RerankResult.chosen` to `links`, using the same source article id.
Extra link metadata is ignored. The Reviewer does not call the generators.

Code checks first reject invalid headline styles, exact duplicates, unknown or
duplicate tags, self-links, missing link evidence, links below the existing
usefulness floors and links exceeding the selection category limits. At most
two same-story links and one related/explainer link can proceed. The current
code uses a usefulness floor of three in all useful categories.

One model request reviews the remaining items together. It checks factual
support, attribution, uncertainty, editorial style, tag relevance and link
usefulness. Insufficient evidence causes a rejection identifying the missing
support. Suggestions retain their original values and stable identifiers such
as `headline-1`. Code rejections cannot be overridden by the model.

Every item has `accepted`, `rejected` or `unreviewed` status and reasons. A
complete review requires exactly one valid model decision for every pending
identifier. Missing, duplicate or extra decisions invalidate the whole model
response. API failures, malformed responses and output truncation preserve code
rejections and leave the remaining items `unreviewed`. These incomplete results
can still be saved with `--output`; the CLI exits with status 1. A complete
review exits with status 0, even when suggestions were rejected. Acceptance
means passing this review and still requires an editor's publication decision.

Each invocation makes at most one generation request, capped at 1,024 output
tokens, with no automatic retry or fallback. Empty batches and batches entirely
rejected by code use no generation request. The default model remains
`gemini-3.5-flash-lite`, and `--model` selects another explicitly. Both configured
Flash models use minimal thinking.

The model receives at most 6,000 source-body characters and 1,000 characters per
eligible linked article. Excerpt lengths and truncation flags are recorded in
the result. These metadata describe the prepared excerpts; `requests` records
whether generation was attempted. The full rendered prompt must fit the
16,000-character guard. Tag definitions are included only when tags need model
review. Character guards do not provide an exact input-token budget.

The standalone `review_suggestions` function accepts article evidence and an
optional shared `RequestBudget`. The CLI reads articles from the database and
can save review results locally. The orchestrator connects review to generation,
optional regeneration and database persistence. The task-13 human evaluation pilot
is recorded below. Unit tests verify
behavior with mocked decisions and do not measure semantic review accuracy.

One live Flash-Lite check used 1,884 reported tokens and correctly rejected the
unsupported approval headline. It also rejected owner-approved link 60→42,
showing a false rejection against the current golden set. The saved result and
disagreement are recorded in the [Reviewer notes](eval/reviewer_design.md).
The completed task-13 pilot records human judgments; broader blind quality
evaluation remains unmeasured.

## Orchestrator and article classification

Task 7 connects the agents sequentially using the
[approved design](eval/orchestrator_design.md). The flow loads an article,
classifies its format, generates headlines, tags and links, reviews the eligible
suggestions and saves the complete or incomplete run state.

Preview the planned stages and request ceilings without making a model request.
This reads the article from the database and only needs `DATABASE_URL`.

```bash
uv run orchestrate.py 60 --dry-run
```

Run the complete flow with a shared maximum of five generation requests.

```bash
uv run orchestrate.py 60 --max-requests 5 --output eval/runs/run-60.json
```

Without `--output`, ordinary runs save to
`eval/runs/run-<article-id>-<run-id>.json`. A dry run saves its plan only when
`--output` is supplied. `--model` selects the model for every model stage.
The CLI exits with status 1 for incomplete work, and 0 for a complete run or a
valid dry-run plan. By default, runs save local JSON and read the database.
`--persist` also stores the terminal run and suggestion history after migration 003.

The [classifier prompt](prompts/classify_v2.txt) chooses `breaking`, `explainer`,
`long_form` or `standard` and gives a short reason. These are article formats,
not claims about current news freshness. Length alone does not establish a
long-form article. Classification uses up to 6,000 body characters, records
truncation, and makes one request capped at 256 output tokens. Explanations aim
for 80–120 characters, with a hard validation limit of 240 characters. A failed
classification remains unavailable rather than silently becoming `standard`.
The classifier can also be used by itself.

```bash
uv run classify.py 60 --output eval/runs/classification-60-v1.json
```

All formats use the same generator set. Sequential execution remains the default.
The optional graph executor runs independent generators in parallel, with
conditional routes for available evidence and review. Both executors support
the opt-in review loop described below.

The shared `RunState` schema in `shared_state.py` contains the source snapshot,
classification, agent outputs, selected link evidence, review input and results,
stage statuses, an ordered trace, request accounting and reported token usage.
The source text is reused across all agents. Link research and review use the
same retrieved link text. Embedding vectors and credentials are excluded from
saved state. Original code rejections remain in the agent outputs, while only
eligible suggestions enter model review.

One `RequestBudget` counts every attempt and spaces request starts by 20 seconds.
Each stage makes at most one generation attempt. Link Researcher fallback is
disabled inside this flow and retains its existing standalone behavior. The
configured output ceilings total 4,096 tokens for all five stages. Input tokens
are additional, and the existing rendered-prompt size guards still apply.

Budget preflight checks the maximum planned attempts before any generation.
With an embedding, the conservative plan requires capacity for five requests;
without one it requires four. Missing embeddings skip link research, permit
the remaining work and mark the run incomplete. No retrieved candidates is a
successful empty link result that uses no link-model request. Review also uses
no request if no eligible suggestions remain.

Quota/service errors, timeouts and invalid model responses stop further
generation. Handled failures preserve completed outputs, mark later stages
skipped and save incomplete state. They never cause retries or automatic model
switching. A skipped review does not approve the saved suggestions.
`reported_token_usage` sums only counts received from agents, and
`token_usage_complete` marks completeness separately for each token field.
Unknown usage on a failed attempt must not be interpreted as zero usage.

The full pipeline is tested offline with mocked HTTP responses. Implementation
verification limits live generation to the standalone classifier; it does not
claim a successful five-stage live run. Details are in the
[orchestrator notes](eval/orchestrator_design.md).

The initial live classifier attempt failed validation without retaining details.
A single diagnostic follow-up used 688 reported tokens and identified a
169-character explanation exceeding v1's 160-character limit. Version 2 raises
the limit to 240 and requests a shorter sentence, keeping the 256-token output
cap. Regression tests cover that response length. The owner's subsequent live
v2 check successfully classified article 60 as `standard` in one request,
reporting 670 input tokens and 36 output tokens, 706 total. The result is saved
locally at `eval/runs/classification-60-v2.json`.

When classification output fails validation, `--output` now saves an incomplete
diagnostic record and the CLI exits with status 1. Diagnostics include safe
field/error codes, response length/shape, explanation length, finish reason and
reported token usage. They exclude raw model output, invalid values and
exception context. A failure still produces no classification label or retry.
Pipeline state retains these details in `classification_failure` and includes
returned usage in its totals even when the classification itself is invalid.

## Graph executor

Task 8 adds a graph executor written with the Python standard library. Preview
its nodes and conditional routes without model calls.

```bash
uv run orchestrate.py 60 --executor graph --dry-run
```

Run the graph explicitly when you want parallel generator branches.

```bash
uv run orchestrate.py 60 --executor graph --output eval/runs/graph-60.json
```

After loading the source and available link evidence, the graph classifies the
article, starts the Headline Writer, Tagger and Link Researcher branches, and
joins their results before review. All article formats retain the same generator
set. The [approved graph design](eval/graph_executor_design.md) includes a diagram
and the implemented failure behavior.

Conditional edges skip link research when the source has no embedding and
complete an empty review locally when no eligible suggestions remain. Missing
embeddings allow other suggestions to be reviewed but leave the overall run
incomplete. A failed model branch instead prevents model review. Existing code
rejections stay in their generator results. A successful empty link selection
does not fail the run.

The synchronized graph budget keeps the five-request default and 20-second
spacing between request admissions. Each model node gets at most one attempt.
The configured output ceiling remains 4,096 tokens, with input tokens additional.
Parallel requests can overlap when an earlier request is still running; pacing
remains active. There are no automatic retries or fallback models in graph mode.

On a failure, the request gate closes and wakes waiting workers. Requests already
admitted may still finish and consume tokens. The graph waits for them and saves
their results and reported usage, then leaves suggestions unreviewed and exits
with an incomplete run. Each branch has its own request counter, so concurrent
requests are not counted against multiple stages.

Database reads and shared-state updates happen in the controlling thread.
Model workers receive evidence snapshots and use separate client instances.
The join assembles one review input in a stable headline/tag/link order. Saved
state adds `executor`, `graph_nodes`, `graph_edges` and `graph_trace`; existing
agent results, stage records and safe classifier diagnostics remain available.
Graph dry runs leave routes requiring model output explicitly unresolved.

The generic executor in `graph_executor.py` validates identifiers, edges and
cycles before executing nodes. A node waits until all its parents settle, then
runs if any incoming route is enabled. Normal edges require a completed parent;
explicit cleanup edges let the join and finish nodes handle failed or skipped
branches. `graph_budget.py` owns synchronized admission and cancellation, and
`graph_pipeline.py` connects the news agents to the graph.

Task 8 was verified with 160 tests, including 26 graph-related tests. They use
mocked HTTP and database responses plus thread synchronization to verify branch overlap,
joining, cancellation, accounting, partial-result preservation and safe failures.
Task 8 implementation verification used no live model requests. Classifier v2
has since passed its standalone live check. The owner's first live graph attempt
stopped on a classifier HTTP 503 response after one request, skipped the later
model stages and saved incomplete state. No token usage was returned for that
attempt. A successful full live run remains unverified; details are in the
[graph verification notes](eval/graph_executor_design.md).

## Review and regeneration loop

Task 9 adds the [approved review loop](eval/review_loop_design.md) to both
executors. Each explicit code or Reviewer rejection goes back to its originating
agent with the rejection reasons and original evidence. Rejections are batched
by agent, and only eligible replacements receive another model review. Accepted
items stay unchanged and provide context for duplicate and conflict checks.

Regeneration is disabled by default. `--max-regenerations` accepts 0, 1 or 2
extra rounds. These are editorial revisions; API failures are never retried.
The existing five-request default still applies. `--max-output-tokens` sets a
run-wide configured output allowance, defaulting to 4,096. Initial generation,
regeneration and every model review share both limits and the same 20-second
request spacing. Before a round starts, there must be capacity for every
affected generator and a review; otherwise the loop stops without spending.

Preview one round with enough capacity for all three generators and its review:

```bash
uv run orchestrate.py 60 --executor graph --max-regenerations 1 --max-requests 9 --max-output-tokens 7936 --dry-run
```

Remove `--dry-run` to make model requests. Use `--executor sequential` for the
same loop after sequential initial generation. One round may use less than the
maximum when only some agents have rejections. The largest two-round run needs
explicit limits of 13 requests and 11,776 configured output tokens. Increasing
the round limit alone never increases either spending allowance.

Each admitted request consumes its full configured output allowance, including
failed calls; short responses do not refund it. Input tokens and schema overhead
are additional. Every rendered prompt remains capped at 16,000 characters.
Returned token counts are recorded separately from configured allowances, and
unknown total usage prevents another regeneration round. These controls cannot
guarantee project-wide quota availability or an exact monetary cost.

An agent may withdraw an unsupported suggestion with a reason, including a
headline; the final selection may contain fewer than three headlines. An
unchanged replacement ends that item's retries. Tags stay within the controlled
vocabulary, and links stay within the original candidate pool and combined
selection quotas. New feedback prompts treat rejection reasons as diagnostics,
not as evidence of new facts.

Saved state retains the initial outputs and review. `suggestion_history` records
stable lineages, immutable version IDs, parent IDs, reasons and verdicts.
`current_suggestion_ids` identifies each lineage's latest version;
`final_accepted_ids` identifies only accepted current versions. `regeneration_rounds`
and `model_attempts` record calls and outcomes, while aggregate usage includes
every round exactly once. Initial stage and graph traces remain available.

A normal budget or iteration stop can leave rejected suggestions in a complete
run. Completion describes execution, not publication approval. Failures preserve
accepted items and partial replacements, leave unfinished replacements unreviewed,
mark the run incomplete and stop further requests. `loop_stop_reason` explains
why regeneration stopped. Older `run_v1` JSON remains readable.

All 191 tests pass, including 31 new loop tests with cases for both executors.
Verification uses mocked HTTP and database responses and made no live Gemini
requests. Full live pipeline verification remains pending.

The owner's subsequent article-60 graph run completed classification, headlines
and tags, then stopped when the link request returned HTTP 503. It made four
requests and saved three headlines and two tags unreviewed in
`eval/runs/graph-60-loop.json`. The successful calls reported 2,512 tokens;
failed-call usage was unknown. Review and regeneration did not run. Details are
in the [live-attempt notes](eval/review_loop_design.md#owners-subsequent-live-attempt).

## Persist runs and editor decisions

Task 10 adds `agent_runs`, `agent_suggestions` and `editor_decisions` through
[migration 003](sql/003_persist_runs_and_decisions.sql). Apply it once, after
001 and 002, using the database configured in `.env`:

```bash
uv run persistence.py migrate
```

Import a saved complete or incomplete run without spending model tokens:

```bash
uv run persistence.py save eval/runs/graph-60-loop.json
uv run persistence.py show 61005b359ad44b099720b6868946c36b
```

The import stores the full run snapshot, reported token usage and completeness
flags, every suggestion version, and its machine-review reasons. All rows save
in one transaction. Importing identical content again is harmless; different
content under the same run ID is rejected. Failed loads can still be recorded,
with the requested article ID retained even if no article row exists.

For future model runs, add `--persist` to either executor's command:

```bash
uv run orchestrate.py 60 --executor graph --max-requests 5 --persist
```

This checks the storage schema before starting model work, saves local JSON,
then persists the terminal run. Database failure leaves the JSON available for
later import and exits nonzero without rerunning any model stages. If the local
file cannot be written, the database save is still attempted. `--persist` is
incompatible with `--dry-run`. Request limits and regeneration settings retain
their existing behavior.

`show` lists current version IDs, content, machine status and the latest human
decision. After reading a suggestion, explicitly record your judgment:

```bash
uv run persistence.py decide RUN_ID VERSION_ID accept --editor YOUR_NAME --note "Your reason"
```

Use `reject` for rejection. Each decision is a separate event tied to the exact
run and version; changing your mind adds another event. It never rewrites a
machine verdict or suggestion. Accepted, rejected and unreviewed versions may
receive human decisions; withdrawn versions have no content to decide on.

The command prints a decision UUID before writing. If delivery fails with an
uncertain outcome, repeat the same command with `--decision-id UUID` to prevent
a duplicate event. A new judgment needs a new UUID. Database triggers reject
updates/deletes to decision history. Editor labels identify local operator actions;
the review page below uses the label supplied when its server starts. The migration enables row security
without browser policies, so database access stays with the backend connection.

All 224 tests pass, including 14 real Postgres integration tests against a
disposable local database. The saved article-60 failure was imported twice and
roundtripped exactly, with five unreviewed suggestions and no editor decisions.
No Gemini calls were made. The owner subsequently applied migration 003 to
Supabase and imported run `61005b359ad44b099720b6868946c36b` with five suggestion
versions, as confirmed by the command output.
See the [persistence notes](eval/persistence_design.md) for transaction behavior
and integration-test setup.

## Review saved runs in the browser

Task 11 adds a local review page. It displays the saved article beside its current
headline, tag and link suggestions. Accept and reject buttons record editor
decisions through the existing persistence functions. Viewing runs and saving
decisions make no Gemini requests; this server only needs `DATABASE_URL`.

With migration 003 already applied and at least one run persisted, install and
build the frontend using Node.js 22.12 or newer, then start the Python server:

```bash
npm --prefix web ci
npm --prefix web run build
uv run review_app.py --editor YOUR_NAME
```

Open [the local review page](http://127.0.0.1:8000). Use `--port 8001` if the
default port is occupied. Select a saved run from the dropdown; older runs load
in pages of 20. A link such as `http://127.0.0.1:8000/?run=RUN_ID` selects a
specific run. For frontend changes, `npm --prefix web run dev` rebuilds the files
on save; keep the Python server running and refresh the browser.

Machine verdicts and editor decisions appear separately. You can add a note,
change a decision later, inspect prior suggestion versions and read saved linked
article evidence. The execution trace shows initial stages, conditional routes,
model attempts, regeneration history and the editor decision log. Incomplete
runs retain available suggestions, and unknown token usage stays explicitly unknown.

A save is shown as confirmed only after the server acknowledges its event.
Failed saves offer **Retry save** with the original decision ID and note. Pending
events survive a reload in the same tab through session storage. Reloading also
reconciles decisions that committed before their acknowledgement was lost. A new
judgment gets a new event; delivery retries do not duplicate it.

The server binds to `127.0.0.1` for a single local operator. The `--editor` value
is an audit label, not a verified login, and the browser cannot override it.
Database credentials stay in Python. Public hosting and multi-user authentication
remain deployment work; this server is intended for local review.

Run the Python and browser checks with:

```bash
uv run python -m unittest discover -s tests
npm --prefix web exec -- playwright install chromium
npm --prefix web run build
npm --prefix web test
```

Browser tests start a separate server with synthetic, in-memory runs. They do
not read `.env`, connect to Supabase or call Gemini. The Python suite skips the
14 optional Postgres integration tests unless their isolated test database is
configured. Implementation and verification details are in the
[review UI notes](eval/review_ui_design.md).

## Daily ingestion and embedding

Task 12 adds [Daily article refresh](.github/workflows/refresh.yml), scheduled
for **09:00 India time daily** (`30 3 * * *`, UTC). It runs ingestion followed
by embedding. GitHub schedules run from the default branch and may start late
under load; public repositories can have schedules disabled after 60 days of
inactivity. See [GitHub's scheduling documentation](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule).

To activate it:

1. Commit and push these changes to the repository's default branch.
2. In **Settings → Secrets and variables → Actions → Repository secrets**, add
   `DATABASE_URL` and `GEMINI_API_KEY` using your existing values. Keep `.env` local.
3. Open **Actions → Daily article refresh → Run workflow**. Leave **dry_run**
   checked for an offline configuration check; uncheck it for an explicit live
   run. The daily scheduled trigger performs live work.

The workflow installs Python 3.12 and the locked uv dependencies, has a 15-minute
timeout, queues concurrent workflow executions, and retains sanitized summaries
and logs as artifacts for 14 days. Secrets are available only to the refresh step.
It does not generate headlines, tags or links. The schedule runs on GitHub, so
your Mac does not need to stay on.

Default limits per invocation are:

| Work | Limit |
| --- | --- |
| Feed | One feed fetch; inspect at most 200 entries |
| Article downloads | At most 10 attempts, with at least one second between attempts |
| Embedding backlog | At most 10 articles whose embedding is missing, oldest ID first |
| Gemini embedding calls | At most one HTTP batch request containing up to 10 inputs |
| Embedding text | At most 2,000 characters per input and 20,000 total submitted characters |
| Automatic retries | None; quota, service, timeout and invalid-output failures stop embedding |

These character guards are not exact token counts. Other scripts and projects
can also consume your provider quota. Increasing `--max-articles` alone does not
increase the request allowance. Explicit multi-request runs wait 20 seconds
between embedding batches. Failed calls consume their request and character
allowances. The model, 768-dimensional normalized vectors and title-plus-first-
1,500-body-character representation are preserved.

Preview the default limits without database access, HTTP requests or model calls:

```bash
uv run scheduled_refresh.py --dry-run
```

Run once with the same limits as the workflow, using `.env`:

```bash
uv run scheduled_refresh.py
```

This writes `var/refresh/latest.json` and a rotating `var/refresh/refresh.log`.
The JSON reports counts, attempted requests, submitted characters, errors and a
lower bound on the remaining embedding backlog. `limited` means the configured
work finished with more left for another invocation; `failed` exits nonzero.
An overlapping invocation exits successfully as `skipped` without external work.
The next daily invocation gets a fresh allowance; there is no same-run retry.

A transaction advisory lock on a dedicated database connection covers both
stages and also protects standalone `ingest.py` and `embed.py`. Each job uses two
database connections while running. Transaction-scoped locking also works with
transaction pooling. Completed articles and embedding batches commit separately;
a later failure preserves them. Any ingestion failure skips embedding for that
invocation. Rerunning checks stored URLs and missing vectors again. Embedding
writes verify that source text is unchanged, and a changed article rolls back
its entire batch instead of saving stale vectors.

Task 12 verification passed all 270 Python tests, including 19 against isolated
local Postgres. No live feed, Supabase or Gemini calls were made, and the GitHub
workflow has not been executed remotely. Operational details and remaining
activation steps are in [the scheduling notes](eval/scheduling_design.md).

## Human evaluation of headlines and the Reviewer

Task 13 has an offline evaluation tool. It shuffles original and generated
headlines, keeps model identities and Reviewer verdicts in a separate answer
key, and scores **your** ratings. It makes no Gemini or database requests and
adds no dependencies.

Prepare a rating package from saved outputs:

```bash
uv run eval_quality.py prepare --output eval/runs/task13-pilot
```

The default [input manifest](eval/task13_inputs.json) references local saved
files under `eval/runs/`, which are ignored by Git. A fresh clone needs those
inputs or another manifest passed with `--manifest`. Output directories must be
new so a previous shuffle and its ratings cannot be overwritten accidentally.

1. Open `eval/runs/task13-pilot/headlines.html` in your browser. Read the article
   and rate factual support, clarity, usefulness and prior familiarity. Enter
   your name and click **Download ratings**.
2. After finishing the headlines, open `reviewer.html`. Judge each suggestion
   against the displayed evidence and rules, then download those ratings too.
3. Keep `answer_key.json` closed until both sets of ratings are final. The
   Reviewer page reveals the source title, so completing it first would affect
   the headline comparison.

Both pages work offline. They can restore a browser draft or import a downloaded
ratings file; keep the downloaded files as your portable copies. Partial ratings
are allowed. These labels are separate from production editor decisions.

Score the downloaded files (adjust filenames if your browser adds a suffix):

```bash
uv run eval_quality.py score \
  --key eval/runs/task13-pilot/answer_key.json \
  --ratings "$HOME/Downloads/headlines_ratings.json" "$HOME/Downloads/reviewer_ratings.json" \
  --output eval/runs/task13-pilot/results.json
```

The JSON report separates original headlines from each model/prompt group and
reports per-article paired differences. Reviewer results count true catches,
false rejections, missed problems and correct acceptances, with denominators.
Missing or unsure judgments are not counted as errors. Zero denominators remain
`null`. Previously approved golden-link labels are a separate regression check;
they never prefill human ratings. The report's `complete` status means all rating
fields were filled, not that the sample establishes general quality.

The current pilot has seven headline texts and four model-reviewed suggestions
for one previously seen article. Five unreviewed suggestions are excluded from
Reviewer accuracy. The four decisions came from a manual smoke test, and their
evidence is reconstructed from a saved corpus snapshot. This validates the
evaluation process; unseen articles and representative pipeline outputs are
needed for a broader blind benchmark. The owner supplied all 11 ratings and
explicitly corrected the approval headline to Reject. The completed
[pilot results](eval/quality_evaluation_results.md) show all seven headlines rated
supported and Reviewer agreement of 3/4: one correct catch, one false link
rejection and two correct acceptances. Final scores are in
`eval/runs/task13-pilot/results.corrected.json`; original submissions and initial
scores are preserved separately. Task 13 is complete for this pilot. See the
[evaluation protocol](eval/quality_evaluation_design.md) for limitations.

## Run cost and latency

Both orchestrators now save UTC start/end times, elapsed seconds and cost
estimates in each run's `metrics` field, including failures and regeneration.
Elapsed time includes request pacing and parallel execution; saving output is
outside the measurement. The React execution trace also displays these metrics.

Declare your project's actual billing tier when estimating cost. This flag
does not change billing settings or request limits:

```bash
uv run orchestrate.py 60 --executor graph --billing-tier free --dry-run
```

A dry run measures preparation only and makes no Gemini requests. For an actual
pipeline run, omit `--dry-run`; normal request/output limits still apply. Use
`--billing-tier paid` for a paid project. The default `unknown` tier reports a
paid-price reference while leaving the tier-based cost unknown.

Prices are versioned in [config/pricing_v1.json](config/pricing_v1.json), checked
against [Google's pricing](https://aistudio.google.com/docs/pricing) on 2027-01-01.
The estimate uses standard uncached text rates and includes thinking output.
It excludes cache discounts, other services and taxes; it is not an invoice.
Supply `--pricing PATH` to use another validated snapshot. Every saved estimate
retains its rate/date, and unknown model prices or missing token usage remain
unknown rather than becoming zero cost.

Inspect an existing saved run without spending model quota:

```bash
uv run run_metrics.py eval/runs/graph-60-loop.json
```

Optional `--billing-tier free` or `paid` recalculates that estimate; for a run
with recorded metrics it preserves the saved rates. `--pricing PATH` explicitly
changes the price snapshot. Add `--output eval/runs/cost-report.json` to write a
separate new report. The original run is never modified. Old runs cannot recover
their original latency and display **not recorded**. For partially reported
usage, the tool shows a known subtotal and request coverage; the full cost stays
unknown, including when a failed call returned no usage.

Metrics persist in the existing run JSONB, so no migration is needed. See the
[cost and latency notes](eval/cost_latency_design.md) for calculation details,
measurement boundaries and validation.

## Python CI checks

The [Pylint workflow](.github/workflows/pylint.yml) now uses Python 3.12 and the
application/development dependencies from `uv.lock`. Pylint 4.2.0 is a pinned
development dependency. The daily refresh installs with `--no-dev` so it does
not need the linter.

Run the same checks locally:

```bash
uv sync --frozen --group dev
git ls-files -z '*.py' | xargs -0 uv run --frozen --no-sync pylint
uv run --frozen --no-sync python -m unittest discover -s tests
```

CI blocks Pylint fatal errors, errors and warnings. Convention (`C`) and
refactoring (`R`) suggestions are optional for this plain-script learning
project; they do not enforce a formatting or docstring policy. To see those
additional recommendations, append `--enable=C,R` to the Pylint command.
Intentional broad exception handlers at failure-reporting boundaries and private
budget access have documented, line-specific exceptions. The corresponding
warnings remain enabled elsewhere.

The workflow runs on pushes, pull requests and manual dispatch, then runs the
offline Python tests. It needs no database or Gemini secrets. The 19 optional
isolated-Postgres tests skip unless their test database is configured. See the
[CI repair notes](eval/ci_review.md) for the failure findings and verification.

## Project structure

```text
.
├── ingest.py                 # Fetch and store BBC Business articles
├── check_db.py               # Verify the database connection
├── review_app.py             # Local review API and frontend server
├── scheduled_refresh.py      # Bounded ingestion and embedding job
├── refresh_support.py        # Shared lock and safe error handling
├── eval_quality.py           # Offline human-evaluation preparation and scoring
├── run_metrics.py            # Run timing and offline cost estimates
├── config/pricing_v1.json    # Versioned standard text pricing
├── .github/workflows/refresh.yml # Daily GitHub Actions trigger
├── web/                      # React interface and browser tests
├── sql/                      # Numbered database migrations
└── src/discover_agent/       # Application package
```
