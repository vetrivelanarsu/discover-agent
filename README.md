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

## Stack

- Python 3.12 and [uv](https://docs.astral.sh/uv/)
- Postgres with pgvector on Supabase
- Gemini through `google-genai`
- psycopg 3 for database access
- Pydantic for structured schemas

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

Each article is reported as `OK`, `SKIPPED`, `TOO SHORT`, or `FAILED`, followed
by a summary for the run. Individual article failures do not stop the remaining
feed from being processed.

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
These limits apply to reranking and link evaluation. `embed.py` retains its
existing batching and retry behavior.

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
The script only reads the database. Run persistence remains task 10. See the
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
can save review results locally. Orchestration, regeneration loops, database
run persistence and human evaluation remain later tasks. Unit tests verify
behavior with mocked decisions and do not measure semantic review accuracy.

One live Flash-Lite check used 1,884 reported tokens and correctly rejected the
unsupported approval headline. It also rejected owner-approved link 60→42,
showing a false rejection against the current golden set. The saved result and
disagreement are recorded in the [Reviewer notes](eval/reviewer_design.md).
Human quality evaluation remains task 13.

## Project structure

```text
.
├── ingest.py                 # Fetch and store BBC Business articles
├── check_db.py               # Verify the database connection
├── sql/                      # Numbered database migrations
└── src/discover_agent/       # Application package
```
