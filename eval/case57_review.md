# Case 57 link review

Reviewed on 2026-12-31 for task 1 in PLAN.md.

The source is article 57, "'Nightmare' for taxi drivers as fuel prices soar".
The comparison uses the stored article bodies and the 15 candidates retrieved
from Supabase. These observations describe this corpus.

## Editorial connections

| Candidate | Connection to the source | Limitation |
| --- | --- | --- |
| 9, Ed Davey's proposed fuel duty cut | A proposed response to the fuel costs affecting the drivers in the source. | The cut is a proposal. It does not provide relief already available to readers. |
| 15, JP Morgan's oil-price uncertainty | Background on the conflict, shipping disruption and oil prices behind the costs described in the source. | The article focuses on uncertainty and investors. It offers no practical remedy for drivers. |

Both articles have a direct connection supported by their full bodies. The
editorial question is whether the third link should prioritize a proposed policy
response or background on the cause and possible persistence of high prices.

## Retrieval and selection

| Candidate | Position among retrieved candidates | Cosine similarity |
| --- | --- | --- |
| 15 | 3 | 0.8140 |
| 9 | 8 | 0.7836 |

Both candidates are included in the model input. Retrieval includes article 9
despite its lower similarity. The current selector permits at most two same-story links
and one related link or explainer. It ranks candidates within each group by
usefulness, then similarity, then article ID.

If both candidates receive the same usefulness score and both are classified
as related or explainer, article 15 ranks ahead of article 9 on similarity.
Other candidates can still win the one available slot.

The model receives the first 1,500 characters of the source and only the first
400 characters of each candidate body, plus titles. The full-body editorial
comparison therefore has more evidence than the reranker sees.

## Current evaluation expectations

Case 57 requires articles 59, 58 and 9, and treats article 15 as acceptable.
Consequently, choosing 59, 58 and 15 records two required links, one acceptable
link and one missed required link. That result reflects the existing editorial
preference for article 9.

## Model comparison

The first request to gemini-3.8-flash failed with 504 DEADLINE_EXCEEDED and
returned no assessments. A retry with a longer timeout failed with 503
UNAVAILABLE. The configured fallback, gemini-3.7-flash, also returned 503
UNAVAILABLE on all five application attempts. Those attempts returned no usable
assessments. The SDK could retry internally as well, so these application counts
do not establish the number of HTTP requests. Internal and application retries
have now been disabled for reranking.

The earlier planned three successful model runs could not be collected. The
follow-up uses one generation request to conserve the user's quota.

The source and candidate snapshot is saved locally in
`eval/runs/case57-input-20261231.json`. That directory is already ignored by Git.
The snapshot includes the exact prompt, candidate bodies, existing labels and
attempt outcomes. Evaluation replay requires successful assessments.

One live evaluation with `gemini-3.5-flash-lite` subsequently succeeded. The
API key's model listing includes that model and the new fallback,
`gemini-3.6-flash`. Only Flash-Lite was tested with a generation request.

| Candidate | Classification | Usefulness | Selected |
| --- | --- | --- | --- |
| 59 | same_story | 5 | Yes |
| 58 | same_story | 5 | Yes |
| 9 | related | 4 | No |
| 15 | explainer | 4 | Yes |

The model described article 9 as useful policy context and article 15 as
background on the conflict behind oil prices. The equal usefulness scores mean
similarity decided the third link in this run. One run provides no evidence
about stability across repeated generations or other cases.

The response reported 2,591 input tokens, 830 output tokens and 3,421 total
tokens. A separate thinking-token count was absent. There was no retry or
fallback. The successful replay file is saved locally at
`eval/runs/gemini-3-5-flash-lite-20261231T063835Z.json`.

## Decision and outstanding work

Keep the current prompt and golden labels pending the owner's editorial
decision. The full-body comparison supports both candidates
as useful, but does not establish that article 15 should replace article 9 as
the required third link.

Task 1 remains open for the editorial preference and resulting prompt or golden
label change. The model availability blocker is resolved. More generations are
optional evidence and consume additional quota. Model consistency alone is
insufficient grounds to relabel the golden set.
