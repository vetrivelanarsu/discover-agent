# Discover Agent Plan

This project is for learning AI engineering end to end, as well as building a
working system. Work through the tasks one at a time. Unchecked tasks are pending;
mark them done as they finish and record relevant decisions or results here.

## Done

* Ingestion from BBC Business RSS with deduplication (ingest.py)
* Body cleaning for footers and reader callouts (clean_body)
* Article embeddings: title plus first 1500 characters, 768 dims, normalized (embed.py)
* Raw vector search (similar.py)
* Two stage link reranker with v3 prompt, usefulness scores, deterministic selection, request limits and fallback model (rerank.py)
* Unit tests (tests/) and a multi run link eval (eval_links.py, eval/link_cases.json)

## Finish the Link Researcher

- [x] **1. Settle the Ed Davey question.** Compare the usefulness scores for
  articles 9 and 15, then either adjust the prompt or move article 15 in the golden
  set. Record the reasoning behind the decision.
  Progress 2026-12-31 — switched to Flash-Lite 3.5 with Flash 3.6 fallback and
  bounded requests/tokens. One live run used 3,421 tokens and scored articles 9
  and 15 at 4/5, selecting 15 by similarity. Evidence is in eval/case57_review.md.
  Result — require 59 and 58 plus either 9 or 15, since both provide direct context.
  Added alternative-group scoring and offline replay with current labels. The saved
  run fulfils all three requirements for both methods. All 34 tests pass, with no
  additional Gemini calls. Prompt and selection logic remain unchanged.
- [x] **2. Grow the golden set.** Expand it from 3 cases to about 10, using the
  newer articles in the corpus.
  Result 2026-12-31 — adopted seven owner-approved cases for a total of ten,
  including no-link cases 50 and 54. Verified IDs, labels and retrieval coverage
  offline, with all 34 tests passing and zero Gemini calls. Reasoning and audit
  are in eval/golden_set_review.md. Live model scoring of the additions remains unmeasured.
- [x] **3. Define when to return no links.** Decide a clear rule for when the
  Link Researcher should return no links at all.
  Result: implemented floors of same_story usefulness >= 3 and related/explainer
  usefulness >= 4; return no links instead of padding below those floors. Eval
  note: case 22 should-link article 21 dropped from 3/3 before to 1/3 after.

## Build the other agents

- [x] **4. Build the Headline Writer.** Add a versioned prompt, a Pydantic schema,
  and plain code checks for length and style rules before anything reaches a
  model reviewer.
  Result 2026-12-31 — added headline_v1 and headlines.py with three candidates,
  a 90-character limit, per-item rejection reasons, one-request/512-token caps
  and explicit body-truncation metadata. All 52 tests pass. Flash-Lite returned
  503, then one explicit Flash 3.6 check succeeded using 727 reported tokens.
  Factual and full editorial review remain task 6. Details are in eval/headline_writer_review.md.
- [x] **5. Build the Tagger.** Define a controlled tag vocabulary and use it for
  tagging. It may be folded into another agent if it does not earn its place.
  Result 2026-12-31 — added a separate Tagger with 18 versioned tag definitions,
  zero-to-three selection, per-tag checks and one-request/256-token caps; all
  73 tests pass. One live Flash 3.6 check returned 504 with no retry or usage
  returned. The later owner-run Task 9 check successfully generated two tags with
  Flash-Lite using 1,083 tokens; editorial quality remains unverified.
  Details are in eval/tagger_review.md.
- [x] **6. Build the Reviewer.** Check every suggestion against the article and
  the rules, and reject suggestions with specific reasons.
  Result 2026-12-31 — added reviewer_v1 with per-item decisions, preserved code
  rejections and incomplete results on model failures; all 101 tests pass. One
  live request used 1,884 tokens and caught an unsupported headline, but rejected
  owner-approved link 60→42. Record this false rejection for task 13; details are
  in eval/reviewer_design.md.

## Connect them

- [x] **7. Build the orchestrator and shared state.** Add a classifier that
  decides the article type: breaking, explainer, long form, or standard.
  Result 2026-12-31 — added the approved sequential pipeline, typed run state,
  four-format classifier and shared five-request budget; all 128 tests pass.
  One live classifier request failed schema validation and stopped without retry.
  Full-pipeline verification is offline; see eval/orchestrator_design.md.
  Follow-up — one diagnostic request used 688 tokens and exposed a 169-character
  reason exceeding the 160-character limit. Classifier v2 allows 240 characters
  with the same 256-token output cap, and failures now preserve safe diagnostics
  and usage. All 134 tests pass; the fix was verified offline without another call.
  Live verification — the owner's classifier-v2 run on article 60 returned
  standard in one request using 706 reported tokens. The saved result is
  eval/runs/classification-60-v2.json. Full-pipeline live verification remains pending.
- [x] **8. Write the graph executor by hand.** Support conditional edges,
  parallel branches, and a fan in step before review.
  Result 2026-12-31 — added the approved optional graph executor with parallel
  generators, conditional routes, one join and a synchronized five-request
  budget. All 160 tests pass, including cancellation and preservation of admitted
  work. Zero live model requests; see eval/graph_executor_design.md.
  Owner live attempt — article 60 stopped on classifier HTTP 503 after one
  request; later model stages were skipped and incomplete state was saved to
  eval/runs/graph-60.json. Usage was unavailable. A successful full run remains pending.
- [x] **9. Add the review loop.** Send each rejected item back to its agent with
  the rejection reasons, capped at two retries, with a cost and iteration budget
  per run.
  Result 2026-12-31 — implemented the owner-approved opt-in loop for both executors,
  capped at two rounds with shared request/output allowances, stable item history,
  preserved accepted suggestions and explicit withdrawals. All 191 tests pass;
  zero live requests. Details and usage are in eval/review_loop_design.md.
  Owner live attempt — classification, headlines and tags completed, but links
  returned HTTP 503. Four requests reserved 3,072 output tokens; reported usage
  was 2,512 tokens plus unknown usage for the failed call. Five suggestions were
  saved unreviewed in eval/runs/graph-60-loop.json. Review and regeneration did
  not run; successful full-pipeline and live-loop verification remain pending.

## Make it usable

- [x] **10. Persist runs and decisions.** Add tables for runs, suggestions, and
  editor decisions in numbered migrations starting at `sql/003_...`, so every
  accept and reject is logged.
  Result 2026-12-31 — added migration 003, atomic/idempotent run and version saves,
  append-only editor decisions, JSON import and opt-in orchestrator persistence.
  All 224 tests pass, including 14 against isolated local Postgres; the saved
  article-60 failure roundtrips exactly. Zero Gemini calls. The owner's subsequent
  terminal output confirms migration 003 applied and run
  61005b359ad44b099720b6868946c36b saved with five suggestion versions in Supabase.
  See eval/persistence_design.md.
- [x] **11. Build a small React page.** Show the article on one side and
  suggestions on the other, with accept and reject buttons and a trace panel
  showing which path the article took.
  Result 2027-01-01 — added a local React review page with persisted decisions,
  retry recovery and execution traces; 224 Python and 13 browser tests pass
  (14 optional Postgres tests skipped). Read-only Supabase verification found the
  saved run and five suggestions; zero Gemini calls or real editor decisions.
  See eval/review_ui_design.md; public authentication remains deployment work.
- [x] **12. Schedule ingestion and embedding.** Add a trigger so ingest and
  embed run on a schedule instead of by hand.
  Result 2027-01-01 — added the owner-selected daily 09:00 IST GitHub workflow,
  bounded ingestion/embedding, shared database locking and failure reports; all
  270 tests pass, including 19 against isolated Postgres, with zero Gemini calls.
  The owner's screenshots confirm the workflow was pushed to main and a manual
  run requested; its result remains unverified. See eval/scheduling_design.md.
  CI follow-up — aligned Pylint with Python 3.12 and locked dependencies, fixed
  lint findings and documented an errors/warnings gate. Pylint, 251 Python tests
  and 13 browser tests pass locally; 19 optional DB tests skipped. See eval/ci_review.md.

## Measure and finish

- [x] **13. Evaluate headlines and the Reviewer.** I will rate
  generated and original headlines blind. Track how often the Reviewer catches
  a real problem versus rejecting something fine.
  Progress 2027-01-01 — added offline masked rating pages and scoring; prepared
  seven headline texts and four manual-test Reviewer decisions for article 60.
  Five unreviewed suggestions are excluded. This previously exposed, single-article
  pilot is exploratory. Zero API requests. Pylint, 271 Python and 17 browser tests
  pass; 19 optional DB tests skip.
  See eval/quality_evaluation_design.md and eval/runs/task13-pilot/.
  Result — completed the owner-rated pilot with all 11 ratings and one explicit
  owner correction (approval headline: Accept→Reject), preserving original files.
  All seven headlines rated supported; Reviewer agreement 3/4, with one correct
  catch, one false link rejection and two correct acceptances. Zero new API calls.
  See eval/quality_evaluation_results.md. This completes the pilot, not a broader
  blind benchmark: previously seen article, manual Reviewer cases, no unexposed results.
- [x] **14. Track cost and latency.** Record cost and latency per run.
  Result 2027-01-01 — both executors record monotonic run timing and versioned
  text-cost estimates across failures and regeneration; CLI, saved JSONB and
  the review trace expose estimates, billing assumptions and unknown coverage.
  Added offline reporting for old runs without inventing historical latency.
  Pylint, build, 292 Python and 18 browser checks pass; 19 optional DB tests skip.
  No live API calls or new dependencies; see eval/cost_latency_design.md.
- [ ] **15. Deploy and document the project.** Complete deployment, a README,
  and a demo that I can walk someone through.

## Later, once decision data exists

- [ ] **16. Explore classical ML and fine tuning.** Build the classical ML
  predictor and the fine tuning experiment once enough accept and reject data
  has been collected. Both depend on the decision log from task 10.

## Learning responsibilities

- **Codex can do most of the implementation:** code and tests for the no-links
  rule (3), once I have decided the rule; database tables (10), the React
  page (11), scheduled ingest and embed (12), cost and latency tracking (14), and
  deployment and the README (15).
- **I should lead or rewrite:** the golden set and link quality
  decisions (1–2), and the prompts for the Headline Writer, Tagger, and Reviewer
  (4–6). I decide what a good link is; prompts are central to
  each agent's behavior.
- **Sketch the graph before implementation:** I should design
  the state object, nodes, and edges (7–8), then read every line of the code Codex
  writes.
- **Keep headline ratings human:** my blind judgment supplies
  the evidence for task 13.

For every task, I should be able to explain how the result works
in an interview. If that is not possible, I should slow down and read the code before
moving on.

## Working rules for Codex

* Do only the task I name. Do not start the next one.
* Never change prompt files for tasks marked as mine unless I ask.
* After finishing, update the checkbox here and note any decision or result in one line.
* If a task needs a design choice that is mine to make, ask me before coding.
