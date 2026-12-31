# Link test cases

For each article: links a good Link Researcher should suggest, links that
are acceptable but not required, and candidates it should reject even
though similarity ranks them high.

Standard: prefer same story coverage, then related stories and explainers.
A thematic link is only worth suggesting when it would genuinely help a
reader. Suggesting fewer links is better than forcing weak ones.

`should_link` lists individually required articles. Each `should_link_one_of`
group adds one requirement that any member can satisfy. Returning both members
still earns only one point for that group. Group IDs must be unique and must
not overlap with other labels. `should_link` and `missed` in the evaluation
report count these requirements, including the alternative groups.

The set contains ten cases, including two with `expect_none` set to true.
For those cases, any selected link fails the no-link expectation, including
links outside the explicit rejection list. The seven additions were approved
on 2026-12-31. Their reasoning and retrieval audit are recorded in
[the golden set review](golden_set_review.md).

## 57: 'Nightmare' for taxi drivers as fuel prices soar

Both same-story articles are required.

- 59 Soaring fuel costs hit small businesses (same story)
- 58 Rising fuel prices 'cost tow truck business £10k' (same story)

Either of these articles satisfies the third-link requirement.

- 9 Ed Davey calls for immediate 10p cut to fuel duty (related, policy response)
- 15 JP Morgan struggling to forecast oil prices (background, cause of price rise)

Article 9 offers a proposed policy response to drivers' costs. Article 15 helps
explain the source and uncertainty of those costs. Both have a direct editorial
connection, so either is a valid third link. The saved model run scored both
4/5 and selected 15 on similarity. The model's tie is supporting evidence for
the comparison, while the article content supplies the reason for this rule.

Article 26 is acceptable but does not satisfy the third-link requirement.

- 26 Interest rates held but Bank signals rise if energy prices stay high (background)

These candidates should be rejected.

- 43 Aviation faces hotter, stormier skies (surface match on disruption)
- 55 Repeated air traffic control failures (surface match on transport)
- 49 Unexpected UK borrowing surge (economy, not fuel)

## 55: Repeated air traffic control failures leave us in worrying territory

Should link:
- 1 Airlines criticise air traffic control as second glitch causes more disruption (same story)
- 16 Flight chaos caused by 'millisecond' software defect, report says (same story, cause)
- 2 What are my rights if my flight is cancelled or delayed? (explainer)

Acceptable:
- 43 Aviation faces hotter, stormier skies (related, wider disruption theme)

Should reject:
- 56 Flights at major US airports delayed after cable cut (different country, unrelated cause)
- 46 The furious dispute over what caused Air India flight 171 to crash (aviation, different story)
- 30 The extreme engineering of aircraft windows (aviation, unrelated)
- 17 Ryanair boss apologises over remarks (aviation, unrelated)

## 22: 'Insufficient funds' to pay Brewdog creditors after takeover deal

Should link:
- 21 Thames Water rescue deal should be rejected - MPs (related, corporate rescue and creditors)

Acceptable:
- 20 British Steel plan lacks credibility, MPs say (related, struggling company)

Should reject:
- 58 Rising fuel prices 'cost tow truck business £10k' (small business costs, not insolvency)
- 59 Soaring fuel costs hit small businesses (same)
- 48 Sir Jim Ratcliffe suspends production (industry, different issue)

## 48 — Ineos suspends production over high gas prices

Require article 13, Ratcliffe's earlier interview about UK energy policy and
confidence in the country. The source explicitly refers to that interview.

Accept articles 8, 15 and 26 as optional context about the government's response,
the energy shock and its economic consequences. Reject 30 about aircraft
windows, 22 about Brewdog creditors and 9 about road-fuel duty.

## 49 — UK borrowing rises before the Budget

Require article 26, which explains the Bank of England's response to inflation
and government-bond costs. Accept 15 on oil-price uncertainty and 9 on the
fiscal cost of a proposed fuel-duty cut as optional context.

Reject 58 and 59 about local business costs, 23 about Made in Europe
negotiations and 25 about Japan's interest-rate decision.

## 50 — Veterinary prescription fee rules

Expect no links. The reviewed corpus has no useful veterinary-market or
pet-owner coverage. Reject all 15 retrieved candidates, whose IDs are
58, 59, 22, 48, 54, 9, 3, 12, 42, 26, 25, 60, 35, 2 and 57.

Similar vocabulary about prices, regulation or medical costs is insufficient.
Revisit this expectation when relevant veterinary articles enter the corpus.

## 52 — Pensioners spending their children's inheritance

Require either article 6 on checking pension income or article 39 on family
inheritance expectations. Each addresses a concrete issue raised in the source.
Accept 32 on pension inequality and 45 on younger people's retirement planning
as optional context.

Reject 19 about mortgage products, 37 about birthday promotions, 8 about
Ratcliffe's tax exile and 35 about dental tourism.

## 53 — Climate impacts on Spain

Require article 43 about how physical climate impacts disrupt aviation and
tourism. Accept article 36 as optional context because its full text explicitly
connects changing climatic conditions with farmers diversifying their crops.

Reject 31 about battery competition, 59 and 48 about energy costs, 41 about
cancer-care costs, 30 about aircraft windows and 55 about software-related
air traffic failures. Weather-driven disruption and software failure provide
different explanations.

## 54 — Paramount and Warner Bros merger settlement

Expect no links. The corpus has no other coverage of these companies, the same
litigation or media-merger background. Reject all 15 retrieved candidates,
whose IDs are 5, 18, 50, 11, 22, 51, 30, 48, 12, 35, 4, 15, 21, 23 and 60.

Other lawsuits, takeovers and regulatory decisions do not explain this deal.
Revisit this expectation when relevant media coverage enters the corpus.

## 60 — Tandridge winter support

Require article 42 about NHS Healthy Start payments, which provides relevant
food-support information for eligible low-income families. Eligibility for
Healthy Start and the proposed local winter scheme must be considered separately.

Reject 40's Birmingham baby bank as a local assistance destination for
Tandridge readers. Reject 23, 3, 9, 49 and 39, which cover separate trade,
shopping, fuel-duty, borrowing and family-wealth topics.
