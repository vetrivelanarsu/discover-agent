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
