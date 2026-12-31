# Headline Writer implementation review

Task 4 was implemented on 2026-12-31 using the approved editorial defaults.
The prompt is `prompts/headline_v1.txt`, the implementation is `headlines.py`,
and the unit tests are in `tests/test_headlines.py`.

The model proposes exactly three distinct English headlines of at most 90
characters. The prompt calls for sentence case, neutral tone, supported facts,
preserved attribution and uncertainty, and no clickbait, emoji or exclamation
marks. This is a draft prompt that the project owner can revise.

## Checks before editorial review

The schema rejects malformed output, a count other than three, and non-string
headline values. Each structurally valid item is then checked independently.
Failures retain their original text and specific rejection reasons. Other
items can still proceed to review. Duplicate detection normalises case,
whitespace, typographic quotes and terminal punctuation for comparison.
The output text itself is preserved.

The code catches empty strings, length above 90 Unicode characters, whitespace
and control-character problems, emoji, exclamation marks, all-capital text,
common formatting prefixes and known clickbait phrases. It does not perform
semantic factual review, language detection, general title-case detection or
comprehensive clickbait detection. No model Reviewer is called in task 4.

The script reads the article title and body through a parameterised query.
It sends at most 12,000 body characters and records whether that truncates the
article. The entire rendered prompt is capped at 16,000 characters. Character
limits are input-size guards, not token counts. Missing articles and empty
bodies fail before generation. No database rows are modified.

The implementation reuses the existing model names, request-budget object and
safe API-error messages from `rerank.py`. It adds no dependencies or frameworks.
Each invocation uses one generation request with no automatic retry or fallback.
The response cap is 512 tokens, and the configured Flash models use minimal
thinking. Invalid output is reported without requesting replacement headlines.

## Verification

All 52 unit tests pass, including 18 Headline Writer tests. Tests cover schema
shape, the length boundary, typography, duplicates, per-item rejection, body
truncation, database lookup, quota controls and JSON saving. Tests use mocked
HTTP transport to verify that SDK retry settings cannot multiply a 429, 503 or
504 into repeated generation requests.

Two live invocations used source article 60, the Tandridge winter-support
proposal. The first used the default Flash-Lite model and returned HTTP 503.
It stopped after one request. A second invocation explicitly selected
`gemini-3.6-flash` and succeeded.

The successful invocation reported 624 input tokens, 103 output tokens and
727 total tokens. No separate thinking-token count was returned. Token usage
for the failed invocation was unavailable, so 727 describes only the successful
response. The article body was supplied without truncation.

The returned candidates were as follows.

- Tandridge council considers £150,000 winter support scheme
- Tandridge District Council plans £150,000 fund for vulnerable residents
- Proposal for £150,000 winter support scheme goes to Tandridge councillors

All three passed the mechanical checks. They retain the proposal status and
the funding amount stated in the source. They remain subject to editorial
review. This single example does not establish performance across the corpus
or replace the later blind headline evaluation in task 13.

The checked result is saved locally at `eval/runs/headlines-60-v1.json`, in the
existing Git-ignored directory. It includes accepted-for-review text, rejected
items, model and prompt identifiers, input truncation details and returned token
usage. Task 10 will add database persistence for runs and decisions.
