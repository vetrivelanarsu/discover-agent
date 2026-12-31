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

## Project structure

```text
.
├── ingest.py                 # Fetch and store BBC Business articles
├── check_db.py               # Verify the database connection
├── sql/                      # Numbered database migrations
└── src/discover_agent/       # Application package
```
