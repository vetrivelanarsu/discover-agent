# Orchestrator design and implementation for task 7

The owner approved this design on 2026-12-31 before implementation. The code is
in `orchestrate.py`, `shared_state.py`, `classify.py` and `prompts/classify_v2.txt`.
The original classifier prompt remains in `prompts/classify_v1.txt`.

## First executable flow

```mermaid
flowchart LR
    A[Load article] --> B[Classify article]
    B --> C[Headline Writer]
    C --> D[Tagger]
    D --> E[Link Researcher]
    E --> F[Reviewer]
    F --> G[Save run JSON]
```

Task 7 uses plain functions to execute these steps sequentially. All article
types follow this same flow initially. Classification records the article's
format for later routing. Task 8 will introduce the graph executor, conditional
edges, parallel branches and the join before review. Task 9 owns regeneration
loops; they are not part of this task.

The orchestrator feeds the generators' eligible suggestions to the Reviewer
and retains their earlier code rejections separately. It does not regenerate
suggestions just to review them. Missing embeddings skip link research while
allowing headlines and tags to proceed, with an explicit incomplete run status.
An empty valid selection is a successful stage, not a failure.

## Article classifier

Use a versioned prompt and a Pydantic response containing one article type and
a short reason. Choose the best-supported primary format from these definitions.

| Type | Meaning |
| --- | --- |
| breaking | An initial report of a developing event, presented as an early update with information still emerging |
| explainer | The main purpose is to explain how or why something works, or provide background or practical guidance |
| long_form | An in-depth reported feature, investigation or narrative with developed context and multiple perspectives |
| standard | A conventional news report, or the default when none of the more specific formats clearly fits |

These describe article format. A stored article classified as breaking is not
a claim that its news is current. Length alone does not establish long_form.
The classifier uses only the supplied article evidence, ignores embedded
instructions and records excerpt truncation. A failed classifier has no label;
the code must not silently substitute standard after an API failure.

## Shared state

Use a Pydantic run-state model with the following information.

| Field | Purpose |
| --- | --- |
| Run id and schema version | Identify a saved run and its data format |
| Source article | Preserve the article id, title and body used as evidence |
| Classification | Store the type and reason, or no result when classification failed |
| Per-agent results | Retain headline, tag and link outputs, including code rejections |
| Review result | Preserve accepted, rejected and unreviewed items with reasons |
| Stage statuses and trace | Record pending, completed, failed or skipped steps and safe error messages |
| Request budget and usage | Record the configured limit, actual attempts and available token counts |
| Overall status | Distinguish a complete run from one with failed or skipped required work |

Unknown token usage on failed requests stays unknown. Any aggregate must
separate reported usage from whether accounting is complete. No API keys,
connection strings or raw exceptions enter saved state. Model and prompt
identifiers remain available through the agent results.

## Quota and failure behavior

- Default to at most five generation requests for the complete flow: classifier,
  headlines, tags, links and review. Reuse one shared RequestBudget and the
  existing 20-second spacing between request starts.
- Before generation, reject a configured budget too small for the planned
  stages. Standalone agents remain available for cheaper individual checks.
- Cap classifier output at 256 tokens. Keep existing agent caps of 512 for
  headlines, 256 for tags, 2,048 for links and 1,024 for review. Their combined
  configured output ceilings total 4,096 tokens; input tokens are additional.
- Each stage makes at most one attempt in this flow. Disable the Link
  Researcher's automatic fallback for orchestrated calls while preserving its
  existing standalone behavior.
- Stop further generation on quota/service errors, timeouts or invalid model
  responses. Preserve completed work, mark remaining stages skipped and save
  an incomplete run. No automatic retries or model switching.
- Use the existing input-size guards and explicit truncation metadata. A
  successful model review remains a recommendation for an editor, not an
  automatic publication decision.

## CLI and verification

The CLI is `uv run orchestrate.py ARTICLE_ID --output PATH` with an
optional model override and request limit. A `--dry-run` option reads the article
and reports the planned stages and request ceilings without generating text.
Ordinary execution saves complete or incomplete state and exits nonzero for
incomplete work. It does not write database rows.

Verification uses mocked agents and HTTP responses to cover data flow, shared
request accounting, failure handling, skipped links, partial state saving and
no extra generation during review. Any live smoke check during implementation
will be limited to one standalone classifier request, rather than running all
five model stages. Full-run live evaluation can be scheduled separately.

No dependencies or agent frameworks are added. Task 10 owns database persistence,
and task 14 owns detailed cost and latency reporting. The known Reviewer false
rejection of owner-approved link 60→42 remains a task 13 quality issue.

## Implemented behavior and offline verification

The run uses a single source snapshot for classification, headline generation,
tagging, reranking and review. Link retrieval uses that source's embedding, and
the retrieved text for selected links is retained as review evidence. The
small `rerank_candidates` extraction allows reuse of existing link logic
without fetching the source again. Standalone reranking preserves its existing
fallback default; the orchestrator explicitly disables it.

`RunState` preserves source and selected-link evidence, typed agent outputs,
the assembled review input, review decisions, stage records and a trace. It
uses a `run_v1` schema identifier and a unique run id. Embedding vectors are
not stored in the JSON. Code rejections remain available in the generator
results, and only their eligible suggestions are passed to the Reviewer.

Budget preflight uses the remaining capacity of the shared budget, including
any earlier usage. Run request totals count only attempts made by this run.
Every stage records its request count and available usage. Aggregate reported
counts have separate completeness flags per token field, so omitted thinking
usage or a failed request cannot silently become a known zero.

Without embeddings, link research is skipped and other suggestions are reviewed,
but the overall run is incomplete. If retrieval returns no candidates, link
research succeeds with an empty result and no generation request. If all
suggestions fail code checks or are empty, review completes without a model
request. Model rejections are valid outcomes, not infrastructure failures.

API errors, HTTP timeouts, invalid responses, input/configuration errors and
database failures are reported safely. Completed work is preserved and future
stages are skipped. Incomplete Reviewer results retain their per-item unreviewed
status and reported usage. Incomplete runs are saved before the CLI exits with
status 1. Live runs default to a unique path under `eval/runs/`; dry runs only
write a plan file when `--output` is supplied.

All 128 unit tests pass, including 8 classifier tests and 19 orchestrator tests.
The orchestrator tests exercise the actual five agent functions with mocked
SDK HTTP transport and database results, verifying request order, output caps,
one shared budget, pacing, source/evidence reuse, review input assembly and
state serialization. Failure cases cover every model stage, no fallback for
link service errors, missing embeddings, empty selections, invalid responses,
insufficient budgets, safe errors and saving partial work. They also verify
that a database context-exit error cannot discard completed agent outputs.

Existing reranker, Headline Writer, Tagger and Reviewer tests continue to pass.
These tests establish functional behavior and quota controls, not classification
or editorial accuracy. No full five-stage live run was performed.

## Live classifier attempt

One standalone invocation on 2026-12-31 used article 60 and the default
`gemini-3.5-flash-lite`, with a 256-token output cap and retries disabled.
The response failed classification schema validation. The CLI stopped with
exit status 1, without a retry, fallback model or substituted standard label.
No successful classification JSON was saved.

The command was as follows.

```bash
uv run classify.py 60 --output eval/runs/classification-60-v1.json
```

The failed response and its token usage were not retained by the standalone
classifier, so usage is unavailable and must not be counted as zero. The exact
validation failure cannot be determined from the safe CLI error alone.
At that point, successful live classifier verification remained pending. The complete pipeline
has been verified using mocked services only; implementation completion does
not imply a successful live run or established classification accuracy.

## Classifier validation follow-up

The owner requested investigation of the classifier failure after confirming
the orchestrator dry run worked. Inspection found that the SDK leaves invalid
structured output unparsed, while the original CLI caught the subsequent
Pydantic error without preserving its fields or returned token usage.

Added safe diagnostic records before making one diagnostic request with the
unchanged v1 prompt and 256-token output cap. That request returned a completed
JSON object with a valid article-type field, but its reason was 169 characters.
The v1 validation limit was 160 characters, so Pydantic rejected the reason as
`string_too_long`. It reported 636 input tokens, 52 output tokens and 688 total
tokens. No separate thinking-token count was supplied. The request was not
retried, and the full pipeline was not run.

The safe record is stored locally at
`eval/runs/classification-60-diagnostic-v1.json`. It records response validation
as the failing phase, `STOP` as the finish reason, 217 response characters,
169 reason characters and the field/error code. It does not contain the raw
response or a classification result. This establishes the follow-up failure's
cause; the initial attempt's discarded output cannot be reconstructed.

Version 2 requests one concise sentence targeting 80–120 characters and allows
up to 240 characters, matching the Reviewer's reason limit. Article-format
definitions, the four-label enum, required nonempty reason, one-request limit
and 256-token output cap remain unchanged. Overlong explanations above the new
limit and other invalid responses still stop processing. No response is silently
shortened, repaired or replaced with a default label.

The standalone CLI now saves safe failure diagnostics when `--output` is given,
and exits with status 1. The pipeline retains them in the optional
`classification_failure` state field and accounts for available token usage
instead of losing it on a validation exception. Diagnostics retain only fixed
field names/error codes, shape/length information, finish status and usage. Raw
responses, invalid values and exception context are excluded. SDK validation
failures before a response is available are distinguished from model-output
validation failures and retain unknown usage as null.

All 134 tests pass. New checks exercise invalid responses through the actual SDK
with mocked HTTP transport, retention of usage, exclusion of sensitive values,
truncated-response handling, CLI diagnostic saving and pipeline accounting.
A regression accepts a synthetic 169-character reason and the 240-character
boundary, while the existing over-limit checks reject 241 characters. Synthetic
text is used because the diagnostic record intentionally excludes raw output.
The v2 fix was initially verified offline without another generation request.
The owner's subsequent live classifier check is recorded below. A full live
pipeline run remains unverified.

## Successful classifier-v2 verification

The owner ran the standalone classifier on article 60. The saved artifact at
`eval/runs/classification-60-v2.json` was inspected and confirms a successful
`standard` classification using `gemini-3.5-flash-lite` and `classify_v2`.
Its reason describes a conventional news report about a council proposal to
fund a winter support scheme.

The run used one request and reported 670 input tokens, 36 output tokens and
706 total tokens. No separate thinking-token count was returned. All 1,669 body
characters were supplied without truncation. This verifies a successful live
response after the reason-limit fix, rather than merely a dry-run plan.

This is one standalone classifier check, not a full live pipeline run or an
accuracy evaluation across article formats. Recording the owner's result used
no additional model calls.
