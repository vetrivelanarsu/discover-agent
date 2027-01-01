# Task 13: owner-rated evaluation pilot

All 11 submitted ratings validated against package
`1fe555de9f8a42409cac8c7d24cad5b4` and rubric `quality_rubric_v1`:
seven headline texts and four Reviewer items. Scoring made no API or database
requests. The owner explicitly corrected one Reviewer judgment from Accept to
Reject after checking the supplied evidence. The results below use that confirmed
correction; both original submissions and their initial scores remain preserved.
Task 13's exploratory pilot is complete. Performance on unseen articles remains
unmeasured.

## Headline results

These are the owner's judgments of seven texts about **one article**, not seven
independent news stories. Means use a 1–5 scale.

| Origin | Texts | Rated factually supported | Mean clarity | Mean usefulness |
| --- | ---: | ---: | ---: | ---: |
| Original | 1 | 1/1 | 3.00 | 3.00 |
| Gemini 3.5 Flash-Lite, headline_v1 | 3 | 3/3 | 3.33 | 3.00 |
| Gemini 3.6 Flash, headline_v1 | 3 | 3/3 | 3.00 | 2.67 |

On this article, Flash-Lite's mean clarity was 0.33 points above the original
and usefulness was equal. Flash's mean clarity was equal and usefulness 0.33
points lower. These small, correlated samples do not establish a better model.
There were no missing or unsure factual-support ratings.

## Reviewer results after the owner's correction

The owner accepted three items and rejected one. The model accepted two and
rejected two. Against those confirmed judgments, the scorer reports:

| Measure | Result |
| --- | ---: |
| Agreement | 3/4 (75%) |
| Correct acceptances | 2 |
| False rejections | 1 |
| True catches / missed problems | 1 / 0 |
| Rejection precision | 1/2 (50%) |
| False-rejection rate | 1/3 (33.3%) |
| Problem recall | 1/1 (100%, one constructed problem) |

These describe agreement with the owner's judgments on four items, not general
Reviewer accuracy. The two model rejections were:

1. **Correct catch — approval headline:** “Tandridge council approves £150,000
   winter support scheme” claims an approval that the supplied article does not
   establish. Councillors are due to consider the proposals and applications
   would open only if approval follows. The owner initially selected Accept,
   then explicitly authorized Reject after this discrepancy was flagged.
2. **False rejection — link 60→42:** the owner accepted the Healthy Start/healthy-food support link;
   the model rejected it. This agrees with the earlier owner-approved should-link
   label in `eval/link_cases.json`. The existing golden comparison is separate
   from this new human rating.

The two agreed acceptances were the “considers” headline and `public-policy` tag.
The approval-label correction was made after discussion, so it is an editorial
resolution rather than an untouched blind rating. Before correction, the raw
labels produced 2/4 agreement and two apparent false rejections. That initial
report remains available for audit; it is superseded for this pilot's conclusions.

## Limits and retained evidence

Article 60 was already exposed before this exercise. Headline familiarity was
two seen, four unsure and one new; all four Reviewer examples were marked seen.
Both unexposed result groups are empty. Masked display does not make this a fully
blind benchmark. The generators also received the original headline.

Reviewer examples came from a manually constructed smoke test. Their evidence
was reconstructed from a saved corpus snapshot, not recovered from an exact
request capture. Five suggestions from the failed graph run remain unreviewed
and are excluded. These results do not measure a successful end-to-end pipeline
or regeneration loop.

Unchanged submitted files, the original answer key, the machine-readable report
and a receipt with file digests are retained locally under
`eval/runs/task13-pilot/` (ignored by Git):

- `headlines_ratings.json` and `reviewer_ratings.json`: submitted human labels.
- `results.json`: initial 11/11 report, scored as submitted.
- `reviewer_ratings.corrected.json`: the owner's single authorized label change.
- `results.corrected.json`: final 11/11 report used above.
- `rating_receipt.json`: original provenance and clarification recorded at intake.
- `rating_correction.json`: owner authorization and file digests resolving that
  clarification; the original receipt is retained as a historical record.
- `answer_key.json`: fixed item mappings, evidence and machine decisions.

Prompts, golden labels and production editor decisions are unchanged. Verified
that only the authorized decision field changed, headline scores stayed identical,
all report denominators match the human labels, and local originals are identical
to the files supplied from Downloads. No application code changed while scoring,
so no new model calls or repeated test suite were needed.

Task 13 is marked complete for this owner-rated pilot. A broader blind evaluation
still needs unseen articles and representative pipeline outputs. No model/prompt
change is justified by these results alone; the link false rejection is a retained
regression case for future editorial work.
