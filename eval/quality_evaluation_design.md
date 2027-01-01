# Headline and Reviewer evaluation: task 13

This task prepares independent human ratings and scores them offline. It does
not change prompts, golden labels, production editor decisions or model results.
PLAN.md reserves actual quality judgments for the owner; blank ratings are not
labels. The owner has now completed this pilot; the results and one explicitly
authorized correction are recorded in quality_evaluation_results.md.

## Available data and limits

The current saved files contain two successful Headline Writer outputs for
article 60: six generated headlines and one original title. They also contain
four model Reviewer decisions from the manually constructed task-6 smoke test.
The graph run stopped before review, leaving five unreviewed suggestions; those
cannot be scored as Reviewer decisions. No new model calls are needed.

The owner has already seen this article and several candidates/verdicts. Article
60 is explicitly marked previously exposed. This is a small pilot for using the
evaluation tools, not a fully blind or representative quality benchmark.
Headline generation also received the original title, so comparisons measure
assisted rewriting rather than writing headlines from article bodies alone.

The corpus's saved source body exactly matches the graph run snapshot; its
article-42 body also matches that run's saved link candidate. Standalone output
files did not store the exact evidence text. Matching their title and excerpt
length to saved corpus text supports reconstruction, but cannot prove what the
earlier request saw. Such Reviewer cases remain exploratory, separately from
cases backed by evidence inside the same run snapshot.

## Human protocol

Complete the headline page before opening the Reviewer page or the answer key.
Headline candidates receive shuffled opaque IDs, with no origin, model or machine
verdict in the rating page. The source title is hidden. An exact leading title
line repeated in the article body is removed for presentation and the omission
is recorded; all substantive body text is preserved. The private answer key is
kept outside the rating pages. Masking does not erase prior familiarity.
Exact duplicate texts share a rating while retaining all private origins;
duplicate input files do not inflate counts. Code-rejected headline candidates
are included to avoid selecting only candidates that passed checks.

For each headline, the owner records:

- Factual support: supported, unsupported, or unsure.
- Clarity: 1 (very unclear) through 5 (very clear).
- Usefulness: 1 (misses the central news) through 5 (communicates it very well).
- Whether they remember seeing the candidate before: yes, no, or unsure.
- An optional explanatory note.

No weighted quality score or automatic publication threshold is invented. The
dimensions are reported separately. The owner can revise the rubric before
rating; a rubric change requires rebuilding the packet and new ratings.

On the separate Reviewer page, the owner sees each suggestion with the source
and available target excerpts, but no model verdict or reason. They record
accept, reject or unsure, familiarity, and an optional reason. A rejection means
an identifiable issue under the existing editorial rules; uncertainty should
be recorded as unsure. Source titles are visible on this page because they were
part of the Reviewer evidence. Headline, tag and link rules accompany the page.
Proposed link categories and usefulness scores remain visible because they are
part of the suggestion being judged; they are not the hidden Reviewer verdict.
The importer currently supports reviewer_v1 and tag_vocabulary_v1, and evaluates
initial generation/review outputs only, not regenerated versions. A new policy
version needs a matching human rubric before it can be imported.

Ratings describe this evaluation only; they do not write production editor
decisions. Existing approved golden link labels are reported separately as
regression evidence and never prefill these independent ratings.

## Scoring

Headline summaries separate originals from each model/prompt group, state sample
and source-article counts, and compare per-article generated averages with the
same article's original. Missing dimensions and unsure factual labels are
reported explicitly. There is no automatic winner or headline accuracy claim
before human labels exist. Previously exposed or recognized/uncertain cases are
excluded from the unexposed comparison and retained in exploratory summaries.
The unexposed headline comparison also requires a fully rated case. Unsure factual
answers remain unsure rather than being converted to binary labels.

For the Reviewer, a problem is the positive class: human reject versus model
reject is a true catch; human accept versus model reject is a false rejection;
human reject versus model accept is a missed problem; accepting an acceptable
item is a correct acceptance. Reports include counts and denominators for problem
recall, rejection precision, false-rejection rate and overall agreement. Zero
denominators produce null, not zero or perfect scores. Unsure/missing labels,
code-only judgments and unreviewed suggestions do not enter model accuracy.
Manual smoke tests and pipeline outputs stay in separate groups. Evidence
reconstruction and prior exposure are explicit limitations on primary results.
Unexposed Reviewer results require pipeline provenance, evidence inside the same
run, no declared prior exposure, and a human judgment with familiarity marked new.

The known link 60→42 disagreement is retained as an existing golden-label
regression; it is not a new human rating or an estimate of overall accuracy.

## Verification — 2027-01-01

- Pylint passes for existing Python files and the new evaluator/tests.
- The full Python suite passes: 271 passed, 19 optional Postgres tests skipped.
  Twenty new synthetic tests cover masking, deduplication, evidence mismatch,
  model-only verdicts, strict rating validation, paired article weighting,
  confusion-matrix denominators, missing labels and offline CLI operation.
- All 17 browser tests pass, including four new evaluation tests for downloads,
  draft/import recovery, invalid-file handling, safe text rendering, mobile
  layout and absence of network requests from the rating pages.
- The actual local pilot was prepared with seven headline texts and four
  Reviewer items. Its blank baseline reports `awaiting_ratings`, 0/11 complete,
  and no human accuracy score. Five unreviewed items remain excluded.

The owner subsequently supplied all 11 ratings. They validated and were scored
offline; unchanged copies and `results.json` are saved with the pilot. The owner
then corrected the approval headline from Accept to Reject; a separate rating
file, correction audit and `results.corrected.json` preserve that decision without
overwriting the originals. See [the results](quality_evaluation_results.md).
The scoring command is in README.md. No live model, feed or database requests
were made for this task. Task 13 is complete for this exploratory pilot; it cannot
establish performance on unseen articles.
