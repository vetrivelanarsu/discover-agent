# Tagger implementation review

Task 5 was implemented on 2026-12-31 using the owner-approved separate Tagger
design, vocabulary and zero-to-three tag limit. The implementation is
`tagger.py`, with `prompts/tagger_v1.txt`, `prompts/tag_vocabulary_v1.json` and
`tests/test_tagger.py`. No dependencies or agent frameworks were added.

## Vocabulary and checks

The controlled vocabulary contains 18 tags, each with a definition in the
versioned JSON file. That file is the single source used by both the prompt
and the membership check. Definitions distinguish overlapping subjects such
as AI versus technology and pensions versus personal finance. Public policy
requires a substantive government or regulatory topic; companies requires a
corporate topic beyond a company name appearing in the article.

The model may select zero to three tags, ordered by relevance. It is instructed
to cover substantial subjects, use specific tags and avoid padding. Article
content is treated as evidence, with embedded instructions explicitly excluded.

Pydantic rejects malformed responses, missing arrays, non-string values and
more than three tags. Membership and duplicate checks then operate per item.
Unknown tags are rejected without changing case, whitespace or spelling. The
first occurrence of a valid tag remains eligible for review; later occurrences
are rejected with a reason. A valid empty selection and a response whose tags
were all rejected remain distinguishable in the saved result.

Code checks do not establish semantic relevance, completeness or compliance
with every editorial rule in the prompt. Valid vocabulary keys can still be
wrong for an article. The later Reviewer and editorial judgment remain needed.

## Input and quota controls

The script uses a parameterised, read-only article lookup without requiring an
embedding. It supplies the title and up to 12,000 body characters, and records
body truncation in both prompt and result. The rendered prompt, including the
vocabulary and JSON escaping, is limited to 16,000 characters. These are size
guards rather than exact token budgets. Invalid input fails before a request
is reserved. The vocabulary is also validated locally before generation.

Each invocation makes one generation request at most, with 256 output tokens
and minimal thinking for the configured Flash models. The per-request SDK
retry limit is one attempt. Quota errors, service errors, timeouts, invalid
responses and rejected tags do not trigger another request or automatic model
fallback. A caller can share the existing request budget with other agents.

Optional JSON output includes prompt and vocabulary versions, model name,
request count, returned usage, truncation details and per-tag check results.
Unavailable token counts remain null. Database persistence is left to task 10.

## Verification

All 73 unit tests pass, including 21 Tagger tests. The new tests cover schema
limits, the approved vocabulary, exact membership, duplicates, empty results,
per-tag rejections, prompt encoding, input truncation and size guards, database
lookup, saved output and suppression of connection details in error messages.
Mock HTTP transport verifies the real SDK request settings and confirms that
429, 503, 504 and timeouts each use only one request even when the client-level
retry setting allows five attempts. No tests use live services.

One live invocation read article 60, the Tandridge winter-support proposal,
and explicitly selected `gemini-3.6-flash`, which had succeeded in the earlier
Headline Writer check. This tagging request returned HTTP 504. The invocation
stopped after one attempt, without retrying or selecting another model.

No tags or token usage were returned, and no successful result JSON was saved.
Unknown usage must not be counted as zero. At that point, live integration and tagging quality
remained unverified; the passing tests established the local behavior using mocked
responses. The attempted command was as follows.

```bash
uv run tagger.py 60 --model gemini-3.6-flash --output eval/runs/tags-60-v1.json
```

The owner's subsequent graph run saved the first successful Tagger result in
`eval/runs/graph-60-loop.json`. On article 60, `gemini-3.5-flash-lite` with
`tagger_v1` generated two tags that passed the code checks in one request,
reporting 1,057 input tokens and 26 output tokens, 1,083 total. The link branch
returned HTTP 503, so the Reviewer did not run and both tags remain unreviewed.
This verifies live Tagger generation and parsing; editorial quality is still
unmeasured. Inspecting the saved artifact made no additional model calls.
