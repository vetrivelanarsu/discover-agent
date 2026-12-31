# Golden set expansion review

Approved by the project owner on 2026-12-31 for task 2.

The active set in `eval/link_cases.json` retains cases 57, 55 and 22 exactly
and adds seven cases, giving ten in total. The owner approved all seven
proposed cases before they were adopted.

The review uses the 60 articles currently stored in Supabase. The newest stored
publication date is 2026-09-22. All seven additions were published on September
21 or 22. No new articles were ingested and no Gemini requests were made.
The local source and retrieval snapshot is saved in the Git-ignored file
`eval/runs/golden-set-corpus-20261231.json`.

| Source | Required links | Acceptable links | Purpose |
| --- | --- | --- | --- |
| 48, Ineos pauses production over gas prices | 13 | 8, 15, 26 | Link a concrete development to an earlier interview explicitly referenced in the source |
| 49, UK borrowing rises before the Budget | 26 | 15, 9 | Prefer an explanation of UK inflation and debt costs over general economic stories |
| 50, veterinary prescription fee rules | None | None | Return no links when the corpus lacks useful veterinary coverage |
| 52, pensioners spend their children's inheritance | Either 6 or 39 | 32, 45 | Accept pension-income guidance or context about family inheritance expectations |
| 53, climate impacts on Spain | 43 | 36 | Link physical climate impacts to effects on tourism and agriculture |
| 54, Paramount and Warner Bros merger settlement | None | None | Reject unrelated lawsuits, companies and regulation |
| 60, Tandridge winter support | 42 | None | Prefer relevant benefit information over aid in another locality |

The two no-link cases set `expect_none` to true and reject all 15 retrieved
candidates. The other cases label selected candidates with strong positive or
negative evidence. Unlabelled candidates remain unjudged. Similarity is used to
check retrieval coverage, and does not determine the editorial labels.

## Case 48

The source describes Ineos suspending production at its Hull plants over gas
costs. It explicitly recalls Ratcliffe's earlier interview criticising UK
energy policy and confidence in the country. Article 13 is that interview and
includes his concerns about gas imports, storage and industrial shutdowns.
It is the required link and ranks first among retrieved candidates.

Article 8 supplies the government's response to the interview. Articles 15 and
26 provide background on the shared energy shock and its wider economic
consequences. They are acceptable without being individually required.

Reject article 30 about aircraft windows, article 22 about Brewdog creditors,
and article 9 about road-fuel duty. Road-fuel taxation does not explain the
industrial gas costs that caused these plant closures.

## Case 49

The source links unexpectedly high UK borrowing to inflation and debt interest.
Article 26 explains the Bank of England's response to the same energy-led
inflation and its changes to government-bond sales. It directly addresses the
mechanism behind the source's borrowing-cost discussion and ranks first.

Article 15 gives energy-price background. Article 9 describes a proposed
fuel-duty cut with a fiscal cost, making it optional context for Budget choices.
Neither replaces the required explanation of UK borrowing conditions.

Reject local business-cost stories 58 and 59, the separate Made in Europe
negotiation in 23, and Japan's interest-rate decision in 25. These share economy
or energy vocabulary but do not explain the UK public-finance development.

## Case 50

The source concerns legally binding veterinary price-transparency and
prescription-fee rules. No other stored article concerns the veterinary market,
the same investigation or pet-owner guidance.

All 15 retrieved candidates are rejected. The closest candidates, 58 and 59,
describe businesses facing higher fuel costs. Article 54 concerns a US media
merger. Article 35 concerns human dental tourism. Article 2 concerns airline
passenger rights. None provides useful veterinary context.

This no-link judgment applies to the reviewed corpus. New veterinary coverage
could require revisiting it after future ingestion.

## Case 52

The source discusses retirement income, spending during retirement and adult
children's expectations of an inheritance. Article 6 explains checking state
pension income, which the source explicitly discusses. Article 39 addresses
family expectations, communication and inheritance disputes. Either is a
useful context, so the requirement is `[[6, 39]]`.

Articles 32 and 45 supply optional context on pension inequality and future
retirement planning. Reject article 19 about mortgage products, 37 about
birthday promotions, 8 about Ratcliffe's tax exile, and 35 about dental tourism.
Their connections rely on broad money, age or travel themes.

## Case 53

The source describes economic damage from heat, fires, drought and floods in
Spain, including effects on tourism. Article 43 explains how storms, heat,
flooding and climate change disrupt travel and increase costs. It ranks first
and is the required explanation of an additional physical impact on tourism.

Article 36 is acceptable because its full text explicitly connects changing
climatic conditions with farmers diversifying away from coffee and pepper.
Its India-specific avocado market focus makes it optional context.

Reject battery-industry competition in 31, fuel-cost stories 59 and 48,
cancer-care costs in 41, aircraft windows in 30, and software-related air
traffic failures in 55. They do not explain the physical climate impacts in
the source. The distinction between weather disruption in 43 and a software
failure in 55 is central to this case.

## Case 54

The source concerns the Paramount and Warner Bros merger, legal settlement,
film-production obligations and editorial independence commitments. No other
stored article covers those companies, the same litigation or media-merger
background.

All 15 retrieved candidates are rejected. The leading matches concern AI
diplomacy in 5, Buffett's retirement in 18 and veterinary regulation in 50.
Article 51 concerns a different lawsuit, and article 22 a different takeover.
Those shared labels do not supply useful context for this media deal.

This no-link judgment must be reconsidered if relevant media coverage is added.

## Case 60

The source concerns a proposed Tandridge scheme for vulnerable households,
including families with dependent children. Article 42 gives information about
NHS Healthy Start payments for eligible low-income families and ranks first.
The reporting focuses on northern England, while the described benefit has
broader relevance to families seeking help with essentials. Eligibility for
the two schemes must not be presented as interchangeable.

Reject article 40's Birmingham baby bank as a local assistance destination for
Tandridge readers. Also reject separate topics in 23, 3, 9, 49 and 39 covering
trade policy, tourist shopping, proposed fuel-duty cuts, public borrowing and
family wealth disputes. These do not help readers understand or access this
local winter-support proposal.

## Verification and limits

The offline audit verified that all ten case definitions reference existing,
embedded articles, contain no self-links or overlapping categories, and have
requirements that fit the three-link output limit. All labelled candidates in
the seven new cases occur in their source's 15 retrieved candidates. Each
no-link case rejects its entire retrieved set and contains no positive labels.
Required alternatives count as one requirement.

The retrieval baseline meets four of the five new positive requirements. It
misses both retirement alternatives for case 52, selects 13 explicitly rejected
links across the seven new cases, and fails both no-link expectations. These
are retrieval-only observations. No new model assessments were generated.
The detailed local audit is saved in
`eval/runs/golden-set-audit-20261231.json`.

The existing three cases keep their earlier judgments, including the broader
corporate-rescue connection in case 22. This expansion does not retroactively
change those decisions. New judgments are based on the stored article content.
No external fact-check of the articles or live reranker evaluation was performed.

The production evaluator still has its three-request default budget. A ten-case
live evaluation requires an explicit larger budget. Individual cases can be
evaluated with a one-request cap after editorial review.

All 34 existing unit tests pass. Additional offline checks confirmed that both
no-link cases fail when any link is selected, even an unlisted ID, and that the
default request budget blocks a ten-case live evaluation before either client
opens. No API quota was consumed for model generation during this task.
