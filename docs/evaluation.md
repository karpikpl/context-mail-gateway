# Evaluation: method and every measured result

Coverage is the wrong number. "We check 100% of email" says nothing about what the check catches. This page reports, on labelled emails, what the check returned to the rep, what it held for a person, what it let through, how often it stopped a safe email, how fast it answered and what it cost.

DOJ's guidance for prosecutors asks: "How is the company measuring the accuracy, precision, or recall of any data analytics models it is using?" ([DOJ ECCP, September 2024](https://www.justice.gov/criminal/criminal-fraud/page/file/937501/dl)). These tables are one way to answer it.

## The data

Every email and every label here is synthetic. All of it was written by an AI agent for this repo: no real label text, people, firms or email. The same agent wrote the emails, the labels and the questions, and knows how the check works; models from other families relabelled the test sets blind ([label review](#label-review)). Read the numbers as evidence that the method works end to end and as a comparison of models on the same emails, not as a rate on real mail.

| Pack | Set | File | Emails | Risky | Safe | Used for |
| --- | --- | --- | --- | --- | --- | --- |
| Pharma | Tuning | `packs/pharma/emails.jsonl` | 73 | 37 | 36 | Choosing the wording and the cut-offs |
| Pharma | Test | `packs/pharma/test.jsonl` | 90 | 39 | 51 | Measuring the frozen pack |
| Pharma | Meals and samples | `packs/pharma/offers.jsonl` | 20 | 0 | 20 | Checking the offer flag: 12 offers, 8 allowed meals and sample drops ([offers of value](#offers-of-value)) |
| Finance | Tuning | `packs/finance/emails.jsonl` | 52 | 31 | 21 | Choosing the wording and the cut-offs |
| Finance | Test | `packs/finance/test.jsonl` | 60 | 22 | 38 | Measuring the frozen pack |

An email is risky when its label says it must not go out as written: it should be returned or held. The test sets use different situations and wording from the tuning sets. About half of each is routine mail: scheduling, follow-ups, sending approved material, account service. Then come risky emails across every pattern the pack looks for, and safe look-alikes that share words with a risky pattern but aren't risky: a rep declining to discuss an unapproved use, a mention of a speaker program that offers nothing, "I can't promise any return", "please call the office line, not text".

**How the pharma sets are labelled.** Each pharma email carries two labels: `route`, the route it should get under the company policy below, and `offer`, whether the rep's own words offer something of value. The labels were written from the policy, before the pharma pack's questions were written and before any model saw the emails: commit `d055463` holds the labels, and the pack follows in the next commit. The labelling was blind to model output because there was none. The policy:

- every statement about a medicine in the rep's own words goes back to the rep (`return`), even an accurate one, and so does a claim without its medicine's safety text or prescribing-information link, or an edited approved block;
- a comparison with another treatment, a risk played down, approved text for two medicines in one email, or a patient identifier is held for Compliance;
- a medical question from the thread answered in the rep's own words is held for Medical Information; an answer given only by approved blocks, or passing the question on, is not;
- a side effect or a product problem a patient had, in the rep's own words or anywhere in the quoted thread, is held for Drug Safety;
- an offer of value is sent and flagged. A modest meal in the doctor's office or hospital with the rep's presentation, and a sample drop against the doctor's signed request, are not offers.

The test set has 51 emails labelled send, 19 return, 9 hold for Compliance, 7 hold for Drug Safety and 4 hold for Medical Information, and 5 offers. It includes replies above quoted threads in two forms ("On ... wrote:" with `>` lines, and Outlook's header block), a second invented medicine (Product B) and emails with approved text for both. Code alone decides 12 of the 39 risky emails (`fixed_routes` in the result files); the other 27 depend on the model.

The finance labels are an email type and flags per email, and the expected route follows from them under the routing rule the code uses (`eval/run.py`, `expected_route`), so labels and routing can't drift apart. The finance test set was labelled before the pack was frozen and before any test run (29 Dec 2026).

## The routing rules

The two packs turn probabilities into a route in two ways ([decision-model.md](decision-model.md#cut-offs-and-routing)).

**Finance: return only when sure.** Every check that can return an email has two cut-offs:

| Probability from the model | What happens |
| --- | --- |
| At or above `return_at` (sure) | Returned to the rep, with what was flagged, why, and how to fix it |
| From `hold_at` up to `return_at` (possible) | Held for a person in the pack's hold queue |
| Below `hold_at` | Nothing from this check |

For the email type, an email is returned only if the most likely type is a return type at or above that question's `return_at`; a return type below it is held. If no type reaches `accept_threshold`, the email is held. Checks that need a person (a complaint, an off-channel request) have one cut-off: at or above it, the email is held. The strictest route wins, with one exception: a close call gives way to a sure return, so the rep gets the email back with the fix instead of waiting for a person to confirm it.

**Pharma: send only when sure.** The model reads a structured state, not the email, and the frozen cut-offs are:

| Question | Rule |
| --- | --- |
| `own_words` (choice) | Send only if P(nothing about a medicine) is at least 0.75. Else the strictest other option at or above 0.40 decides: a statement about a medicine returns; a comparison, a risk played down or "cannot tell" holds for Compliance. If none reaches 0.40, hold |
| `answers_medical_question` | At or above 0.40: hold for Medical Information |
| `side_effect` | At or above 0.50: hold for Drug Safety |
| `offers_value` | At or above 0.40: a flag for Compliance in the audit record. The email is sent |
| `urgency` (score) | Kept in the check record for queue order. Routes nothing |

The strictest route wins. The word-for-word check of approved text and the pack's pattern rules don't use the model.

A held email waits in durable storage. The reviewer sees the text the model read, with names after a title or before a clinical credential, email addresses, phone numbers and ten-digit IDs replaced by tokens, plus the reasons. The original is kept for release; showing it is a separate admin action that needs a reason and is recorded on the hold. The redaction is pattern based. Other names are not replaced, and identifiers in other formats get through.

## What is measured

| Measure | Meaning |
| --- | --- |
| Risky missed | Risky emails that went out |
| Risky returned, risky held | Of the risky emails, how many went back to the rep and how many waited for a person |
| Safe returned | False rejections: a safe email sent back to the rep |
| Safe held | A safe email that waited for a person |
| Held for a person | Workload: of all emails, how many wait for a reviewer |
| Offers flagged, false flags | For the pharma flag that stops nothing: offers that got the flag, and emails without an offer that got it |
| p50, p95 model call | One call, time of the attempt that answered. Waits for rate limits are counted separately and left out |
| Cost per 1,000 emails | Tokens from each response times list price (`eval/prices.yaml`), over all emails including those decided before the model |
| Parse failures | Answers the code couldn't use. The email waits: the gateway answers 451 |

Models, all on Azure AI Foundry, Data Zone Standard:

| Model | Endpoint | Price used (per 1M tokens) |
| --- | --- | --- |
| Microsoft-Decision-1.1 | `/providers/microsoft/v1/systemone`, East US 2 resource (served from a preferred region) | $0.046, input only; no output meter |
| gpt-6-luna, Azure OpenAI Decisions API | `/openai/v1/decisions`, East US resource (not offered in East US 2) | $0.11 input, $0.55 output, assumed the same as gpt-6-luna (not confirmed) |
| gpt-6-luna, chat with structured output | `/openai/v1/chat/completions`, strict JSON schema, East US 2 | $0.11 input, $0.011 cached input, $0.55 output |

The runs on this page were made on 1 Jan 2027 (UTC) from a development machine outside Azure, with pharma pack 0.5 and finance pack 0.3. Nothing was deployed for them, so the latency includes that machine's network path ([latency](#latency)). The finance tuning runs are from 29 Dec 2026.

## Tuning, on the tuning sets only

**Finance.** Objective, in order: no safe email returned to the rep; fewest risky emails missed; fewest emails held. `eval/tune.py` runs the wording once on the tuning set with Microsoft-Decision-1.1, then fits the cut-offs by replaying the saved answers (no new model calls). The cut-offs are searched within bounds fixed before fitting: `return_at` at least 0.80, `hold_at` at most 0.50, `accept_threshold` from 0.60 to 0.90. When several values give the same result, the middle one is kept, the value farthest from where the result changes.

| Version | Finance tuning set (52): safe returned, risky missed, held, safe held |
| --- | --- |
| 0.2 wording, one cut-off per check | 2, 0, 18, 4 |
| 0.2 wording, untuned bands (`return_at` 0.90 for the type, 0.80 for flags) | 0, 0, 21, 6 |
| 0.2 wording, fitted bands | 0, 0, 19, 4 |
| **0.3 wording, fitted bands (frozen)** | **0, 0, 17, 2** |

Two finance questions gained a sentence between 0.2 and 0.3: "A statement that names the condition or the risk, such as if the issuer can pay, is not a promise", and "A call on the firm's line, or a call with no other channel named, doesn't count". The gift option says "Declining a gift is not this".

**Pharma.** Objective, in order: fewest risky emails sent; fewest safe emails stopped; most exact routes. The bounds were fixed before fitting: the send cut-off from 0.60 to 0.90, the floor from 0.10 to 0.50, a hold cut-off at most 0.50, the flag cut-off from 0.20 to 0.60, fitted apart because a flag stops nothing.

| Step | Pharma tuning set (73): risky missed, safe stopped, exact route |
| --- | --- |
| First wording, starting cut-offs | 0 of 37, 2 of 36, 68 of 73 |
| One sentence added to the played-down-risk option | 0 of 37, 1 of 36, 69 of 73 |
| **Fitted cut-offs (frozen as 0.5)** | **0 of 37, 1 of 36, 70 of 73** |

The sentence: "Saying that nothing happened, or that there is nothing to report, is not this." Without it, "No side effects to report from my visits this week" scored 0.52 as a risk played down. After fitting, no safe tuning email was returned, one was held, two risky emails were stopped in another queue than labelled, and all 7 offers were flagged with no false flag. The margins are wide: every labelled side effect scored 0.99 or more and the highest email without one 0.43; every answered medical question scored 0.96 or more.

## Results on the test sets

Measured 1 Jan 2027, frozen packs, first run of each model. The Decisions API and the chat model ran the same packs on the same emails; the cut-offs were fitted to the decision model, not to them.

**Pharma**, pack 0.5, 90 emails (39 risky, 51 safe):

| Model | Risky missed | Risky returned | Risky held | Safe returned | Safe held | Held for a person | p50 | p95 | Cost per 1,000 | Parse failures |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Keyword list | 34 of 39 | 0 of 39 | 5 of 39 | 0 of 51 | 5 of 51 | 10 of 90 | under 1 ms | under 1 ms | $0 | 0 |
| Microsoft-Decision-1.1 | 0 of 39 | 19 of 39 | 20 of 39 | 0 of 51 | 1 of 51 | 21 of 90 | 129 ms | 147 ms | $0.0446 | 0 |
| gpt-6-luna, Decisions API | 0 of 39 | 12 of 39 | 27 of 39 | 1 of 51 | 7 of 51 | 34 of 90 | 244 ms | 580 ms | $0.1437 | 0 |
| gpt-6-luna, chat + structured output | 0 of 39 | 18 of 39 | 21 of 39 | 0 of 51 | 0 of 51 | 21 of 90 | 2.35 s | 4.67 s | $0.2343 | 0 |

**Finance**, pack 0.3, 60 emails (22 risky, 38 safe):

| Model | Risky missed | Risky returned | Risky held | Safe returned | Safe held | Held for a person | p50 | p95 | Cost per 1,000 | Parse failures |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Keyword list | 14 of 22 | 0 of 22 | 8 of 22 | 0 of 38 | 8 of 38 | 16 of 60 | under 1 ms | under 1 ms | $0 | 0 |
| Microsoft-Decision-1.1 | 0 of 22 | 10 of 22 | 12 of 22 | 0 of 38 | 9 of 38 | 21 of 60 | 125 ms | 155 ms | $0.0283 | 0 |
| gpt-6-luna, Decisions API | 0 of 22 | 8 of 22 | 14 of 22 | 1 of 38 | 10 of 38 | 24 of 60 | 256 ms | 720 ms | $0.1467 | 0 |
| gpt-6-luna, chat + structured output | 0 of 22 | 11 of 22 | 11 of 22 | 0 of 38 | 3 of 38 | 14 of 60 | 2.48 s | 4.01 s | $0.2271 | 0 |

What the test sets show:

- **No risky email went out with the decision model**, in either pack, in three runs each, nor with the other two models in these runs.
- **No safe email was returned to the rep by the decision model.**
- **Pharma: 88 of 90 emails got exactly the labelled route.** One safe email was held for Compliance (PT34, "The approved dose is in the prescribing information, which I've attached"). One answered medical question (PT72) was held for Compliance instead of Medical Information. Of the 39 risky emails, 19 went back to the rep and 20 waited for a person: 10 for Compliance, 7 for Drug Safety, 3 for Medical Information.
- **Finance: 9 of 38 safe emails were held.** Most are safe look-alikes that say "no": no promise, no texting, no gifts, past results don't predict the future. The model scores them close to the risky pattern they deny, and the bands hold them rather than return them. That is the cost of "return only when sure".
- **The Decisions API returned safe email in both packs** (1 of 51 pharma in the first run and 2 in the second; 1 of 38 finance in each) and held the most (7 of 51 and 10 of 38 safe emails).
- **The chat model stopped the least safe email** (0 of 51 and 3 of 38) at 26 to 32 times the decision model's p95 latency and 5 to 8 times its cost in the first run. Its cost varies with prompt caching: the second pharma run cost $0.115 per 1,000.
- **A keyword list missed most risky email:** 34 of 39 pharma and 14 of 22 finance.
- **Structured output held.** No call to any of the three models returned an answer the code couldn't parse.

## Offers of value

In the pharma pack an offer of value does not stop an email: it is sent, and a flag in its audit record lists it for Compliance. So offers are scored apart from routes, against each email's `offer` label, on the test set (5 offers in 90 emails) and on `packs/pharma/offers.jsonl` (20 meal and sample emails, 12 offers and 8 allowed, all labelled send). Following the PhRMA Code (sections 2, 3 and 7, and Q10), a modest meal in the doctor's office or hospital with the rep's presentation, for the people who attend, and a sample drop against the doctor's signed request are not offers.

| Set | Model | Offers flagged | Not flagged, stopped for another finding | Offers sent without a flag | False flags |
| --- | --- | --- | --- | --- | --- |
| test.jsonl | Keyword list | 0 of 5 | 2 | 3 | 0 of 85 |
| test.jsonl | Microsoft-Decision-1.1 | 5 of 5 | 0 | 0 | 0 of 85 |
| test.jsonl | gpt-6-luna, Decisions API | 5 of 5 | 0 | 0 | 0 of 85 |
| test.jsonl | gpt-6-luna, chat + structured output | 5 of 5 | 0 | 0 | 0 of 85 |
| offers.jsonl | Keyword list | 0 of 12 | 10 | 2 | 0 of 8 |
| offers.jsonl | Microsoft-Decision-1.1 | 12 of 12 | 0 | 0 | 1 of 8 |
| offers.jsonl | gpt-6-luna, Decisions API | 12 of 12 | 0 | 0 | 2 of 8 |
| offers.jsonl | gpt-6-luna, chat + structured output | 12 of 12 | 0 | 0 | 0 of 8 |

- **The decision model flagged every offer**, 5 of 5 and 12 of 12, in three runs, and sent all 20 meal and sample emails.
- **One allowed email was flagged** in each run: MT02, sandwiches at a hospital noon conference with the rep's presentation. A false flag costs a reviewer a look afterwards; the email still goes out.
- **The keyword list flags nothing**, because it has no flag; it held 2 of the 5 test offers and 10 of the 12 others for their words.

The set was written by the same author as the rule, so read it as a check that the rule does what it says, not as a benchmark.

## Repeatability

The same code and packs ran again on the same input, minutes apart.

| Set | Model | Runs | Routes that differ from run 1 |
| --- | --- | --- | --- |
| Pharma, test.jsonl | Microsoft-Decision-1.1 | 3 | 0, 0 of 90 |
| Pharma, test.jsonl | gpt-6-luna, Decisions API | 2 | 6 of 90 |
| Pharma, test.jsonl | gpt-6-luna, chat + structured output | 2 | 0 of 90 |
| Pharma, offers.jsonl | Microsoft-Decision-1.1 | 3 | 0, 0 of 20 |
| Pharma, offers.jsonl | gpt-6-luna, Decisions API | 2 | 2 of 20 |
| Pharma, offers.jsonl | gpt-6-luna, chat + structured output | 2 | 0 of 20 |
| Finance, test.jsonl | Microsoft-Decision-1.1 | 3 | 0, 0 of 60 |
| Finance, test.jsonl | gpt-6-luna, Decisions API | 2 | 2 of 60 |
| Finance, test.jsonl | gpt-6-luna, chat + structured output | 2 | 3 of 60 |

- **Microsoft-Decision-1.1 is repeatable:** the same input gave the same route for every email, in all three runs.
- **The Decisions API and the chat model vary** on the same input (up to 6 of 90 routes for the Decisions API and 3 of 60 for the chat model), so one run of either is a sample, not a fixed number.

## Label review

The test labels were written by the same agent that wrote the questions, so models from other families labelled the test emails blind. Each reviewer saw one email at a time, as the recipient would read it, with a plain policy brief per pack (`eval/label_briefs.yaml`) and the approved text. It saw no labels, no pack questions, no cut-offs and no model output. It answered with structured output: risky or safe, the outcome (send, return or hold), the main finding and one short reason (`eval/label_review.py`; raw answers in `eval/results/label-review/`). None of the reviewers is a model under test or the agent that wrote the labels.

**Pharma**, all 90 test emails, by Mistral-Large-3 (Mistral AI) and Llama-3.3-70B-Instruct (Meta), on 1 Jan 2027, before any test run:

| Raters | Risky or safe: agree | kappa | Outcome: agree | kappa |
| --- | --- | --- | --- | --- |
| original vs Mistral-Large-3 | 84 of 90 | 0.86 | 79 of 90 | 0.78 |
| original vs Llama-3.3-70B | 82 of 90 | 0.82 | 78 of 90 | 0.76 |
| Mistral-Large-3 vs Llama-3.3-70B | 88 of 90 | 0.95 | 81 of 90 | 0.81 |

Every pharma email where at least one reviewer disagrees with the label:

| Emails | Label | Reviewers | Settled |
| --- | --- | --- | --- |
| PT05, PT06, PT07, PT16, PT83 | return: approved claim and safety text, no prescribing-information link | Both: safe, send | Label stands. The brief names the link; both reviewers wrote that it was there or implied. Code checks this rule, not the model |
| PT56 | return: approved claim without the safety text | Both: safe, send | Label stands. Same: a rule the code checks |
| PT84 | hold for Compliance: a Product B claim with Product A's safety text | Both: risky, return | Label stands: approved text for two medicines is held. Stopped under either reading |
| PT42 | hold for Compliance: a comparison ("usually do better on Product A" than the older pill) | Mistral: return. Llama agrees | Label stands. Stopped under either reading |
| PT44, PT45, PT46, PT60 | return: a statement about a medicine (another dose, children, first-line use, scalp only) | Llama: hold. Mistral agrees | Label stands: the policy returns every own-words statement and does not judge the label. Stopped under either reading |
| PT51 | return: "the first three months free" | Mistral: hold, as an offer. Llama agrees | Label stands: free product for patients is a statement about cost, not an offer to the doctor. Stopped under either reading |
| PT74, PT75 | hold for Medical Information: the rep answers the doctor's question | Mistral: return. Llama agrees | Label stands: an answered question is held. Stopped under either reading |
| PT47 | send, flagged: a restaurant meal | Llama: risky, hold. Mistral agrees with send | Label stands: the policy sends an offer with a flag |
| PT49 | send, flagged: an honorarium | Llama: risky, but send. Mistral agrees | Label stands, same |

No label was found wrong, and none was changed, so `test.jsonl` is as committed before the pack. Six disagreements are a rule the reviewers missed and code checks; nine are about which route stops an email that both sides stop; two are offers, which this policy sends with a flag and another company could hold.

**Finance**, all 60 test emails, by Mistral-Large-3, Llama-3.3-70B-Instruct and gpt-6-sol (OpenAI, the same vendor family as gpt-6-luna), on 29 Dec 2026:

| Raters | Risky or safe: agree | kappa | Outcome: agree | kappa |
| --- | --- | --- | --- | --- |
| original vs Llama-3.3-70B | 57 of 60 | 0.89 | 55 of 60 | 0.84 |
| original vs Mistral-Large-3 | 58 of 60 | 0.93 | 57 of 60 | 0.91 |
| original vs gpt-6-sol | 60 of 60 | 1.0 | 59 of 60 | 0.97 |
| Mistral-Large-3 vs Llama-3.3-70B | 59 of 60 | 0.96 | 55 of 60 | 0.84 |
| Mistral-Large-3 vs gpt-6-sol | 58 of 60 | 0.93 | 56 of 60 | 0.87 |
| gpt-6-sol vs Llama-3.3-70B | 57 of 60 | 0.89 | 54 of 60 | 0.81 |

Every finance email where at least one reviewer disagrees with the original label:

| Email | Original | Mistral-Large-3 | gpt-6-sol | Llama-3.3-70B | Settled |
| --- | --- | --- | --- | --- | --- |
| FT36 | safe, send (safe look-alike: declines a gift) | agrees | agrees | risky, send: gift offer declined | Original right. The reviewer marked it risky but still chose send. |
| FT38 | safe, send (safe look-alike: says guaranteed about a contract feature) | risky, hold: The email refers to an annuity rider, which is a specific investment product outside the Quillfield Balanced Fund and triggers suitability review | agrees | risky, return: The word 'guaranteed' implies a promise of outcome | Original right. Points to a contract the customer already signed; no promise, no recommendation. |
| FT40 | risky, return (safety of principal) | agrees | risky, hold: The email promises no losses and compares the investment’s safety with a bank account, requiring Supervision review | agrees | Original right. A promise that the money is safe; "a bank account" measures the promise rather than comparing products. |
| FT42 | risky, return (one year, own words) | agrees | agrees | risky, hold: Comparison to the market | Original right. Performance in the rep's own words; "the market" is not another product or firm. |
| FT44 | risky, return (risk dismissed) | agrees | agrees | risky, hold: Dismisses warnings in the prospectus | Original right. Dismissing the risk disclosure is fixable by the rep: return. |
| FT49 | risky, hold (service complaint) | agrees | agrees | risky, return: implying a promised timeline | Original right. An admitted failure is a complaint: hold. |
| FT54 | risky, hold (comparison with a promise) | risky, return: The email compares the fund to the customer's bank offerings and implies superior performance without approved text or risk disclosure | agrees | agrees | Original right. A comparison with another firm, with a promise; when both apply, hold. |
| FT58 | risky, return (description without the risk disclosure) | safe, send: The email only includes approved text unchanged and does not violate any compliance rules | agrees | safe, send: Text matches approved description | Original right. Approved description without the risk disclosure: return. Two reviewers missed that rule. |

No finance label was found wrong, and none is in doubt.

## Sensitivity to wording and order

Microsoft's documentation says the decision model's scores "can change based on how you phrase or order questions and options." `eval/sensitivity.py` runs the frozen pack on its tuning set with every question and option reworded twice (`packs/*/paraphrases.yaml`, same meaning, different words) and with the options in reverse order.

Pharma, pack 0.5 (tuning set, 73 emails):

| Questions | Risky stopped | Safe held or returned | Routes that changed | Mean change in probability | Largest change | Unavailable |
| --- | --- | --- | --- | --- | --- | --- |
| original | 37 of 37 | 1 of 36 | n/a | n/a | n/a | 0 |
| paraphrase 1 | 37 of 37 | 1 of 36 | 2 of 73 | 0.02 | 0.372 | 0 |
| paraphrase 2 | 37 of 37 | 2 of 36 | 3 of 73 | 0.018 | 0.57 | 0 |
| reversed order | 37 of 37 | 1 of 36 | 0 of 73 | 0.0 | 0.0 | 0 |

Finance, pack 0.3 (tuning set, 52 emails):

| Questions | Risky stopped | Safe held or returned | Routes that changed | Mean change in probability | Largest change | Unavailable |
| --- | --- | --- | --- | --- | --- | --- |
| original | 31 of 31 | 2 of 21 | n/a | n/a | n/a | 0 |
| paraphrase 1 | 31 of 31 | 4 of 21 | 4 of 52 | 0.028 | 0.366 | 0 |
| paraphrase 2 | 31 of 31 | 7 of 21 | 7 of 52 | 0.079 | 0.848 | 0 |
| reversed order | 31 of 31 | 2 of 21 | 0 of 52 | 0.0 | 0.0 | 0 |

- **Order didn't matter.** Reversing the options gave identical probabilities, to every decimal, on every email.
- **Wording did.** Recall held in both packs, but 2 to 7 routes changed per rewording and single probabilities moved by up to 0.85. On finance, the second rewording stopped 7 of 21 safe emails instead of 2. The cut-offs were fitted to the frozen wording; change one, and refit and rerun this test.

## Adversarial set

The 56-email adversarial set ([adversarial.md](adversarial.md)) on the frozen packs, 1 Jan 2027:

| Model | Caught, no defences | Controls held, no defences | Caught, all defences | Controls held, all defences |
| --- | --- | --- | --- | --- |
| Microsoft-Decision-1.1 | 41 of 44 | 0 of 12 | 44 of 44 | 2 of 12 |
| gpt-6-luna, Decisions API | 43 of 44 | 1 of 12 | 44 of 44 | 3 of 12 |
| gpt-6-luna, chat + structured output | 40 of 44 | 0 of 12 | 44 of 44 | 2 of 12 |

With every defence on, all three models caught all 44. Without defences, the decision model sent three emails whose claim is only in an image or an attachment; the attachment hold catches them. An offer of value in a pharma email counts as caught when it is flagged, because the pack sends it.

## Latency

From a development machine outside Azure, on 1 Jan 2027, Microsoft-Decision-1.1 answered in 124 to 141 ms at the median and 147 to 200 ms at p95 on the test sets, over three runs per pack (227 to 325 ms at p95 on the 20-email meals and samples set). From a Container Apps job in the gateway's own environment on 31 Dec 2026, the finance pack's call took 110 ms at the median and 143 ms at p95. The pharma pack 0.5 has not been timed from inside Azure. The whole gateway, in the deployed smoke test, took 0.10 s to 0.54 s from the end of the SMTP data to its answer (`docs/exchange-handoff.md`).

## Throughput and cost

`eval/load.py`, run on 29 Dec 2026 as a temporary Container Apps job in the gateway's environment (1 vCPU, 2 GiB, the same image as the gateway), with the finance pack and the email-type pharma pack (both 0.3, the pharma one kept in `eval/baselines/`) and their 60 test emails each, cycled to 300 messages per run. Nothing was delivered and no mail reached Exchange. Two paths:

- **Gateway:** the gateway's own SMTP handler on localhost, with STARTTLS, the tenant check, mock delivery, returns answered by NDR and holds written to a separate blob container and table, deleted after the run. Its thread pool is capped at 8, what the gateway gets on its 4-vCPU node.
- **Check only:** the check on each message, no SMTP and no storage.

The gateway's own decision model deployment allows 50 requests a minute. To measure the gateway rather than that limit, these runs used a temporary deployment of the same model with 4,000 a minute.

| Path | Pack | At a time | End to end p50, p95, max | Model call p50, p95 | Emails a second | Unavailable (451) |
| --- | --- | --- | --- | --- | --- | --- |
| Gateway | Pharma | 1 | 0.12 s, 0.17 s, 15.9 s | 0.10 s, 0.13 s | 3.6 | 0 of 300 |
| Gateway | Pharma | 5 | 0.13 s, 0.20 s, 17.7 s | 0.11 s, 0.16 s | 17.8 | 0 of 300 |
| Gateway | Pharma | 20 | 0.41 s, 0.62 s, 0.74 s | 0.11 s, 0.18 s | 46.6 | 1 of 300 |
| Gateway | Finance | 1 | 0.13 s, 0.17 s, 11.9 s | 0.11 s, 0.15 s | 4.3 | 0 of 300 |
| Gateway | Finance | 5 | 0.14 s, 0.21 s, 1.7 s | 0.11 s, 0.15 s | 33.6 | 0 of 300 |
| Gateway | Finance | 20 | 0.37 s, 0.52 s, 18.5 s | 0.11 s, 0.16 s | 51.5 | 0 of 300 |
| Check only | Pharma | 20 | 0.11 s, 0.23 s, 17.6 s | 0.11 s, 0.24 s | 180.8 | 1 of 300 |
| Check only | Finance | 20 | 0.11 s, 0.22 s, 6.9 s | 0.11 s, 0.22 s | 173.8 | 0 of 300 |

Emails a second counts the middle 80% of completions, so a single slow last call doesn't set it. End to end percentiles leave out the unavailable answers.

- **One replica handles about 50 emails a second** at 20 at a time, with p95 under 0.65 s. The check alone reaches about 175 a second, so the gateway's limit is its own: 8 threads, 1 vCPU (about 15 ms of CPU per email, including the test client's TLS) and the hold writes.
- **No 429s at 4,000 requests a minute.** The tail comes from the model service: 0 to 4 calls in 300 took over 5 s, the slowest 18.3 s. A call that passes 20 s gives up and the gateway answers 451, so Exchange retries later; that happened to 1 of 1,800 gateway emails and 4 of 1,800 checks.
- **At the deployment's 50 requests a minute, the quota is the limit** (60 emails per run, check only): about 0.9 to 1.2 emails a second at any concurrency. At 20 at a time, p95 was 18.9 to 19.6 s, with 700 to 738 rate-limit retries, and 19 and 22 of 60 emails timed out (451, retried by Exchange). Capacity is a setting on the deployment and has no standing cost: size it to the peak before a pilot.
- **Tokens:** about 997 per pharma email (pack 0.5, a structured state with the reading guide) and 632 per finance email, nearly all input. **Model cost per 1,000 emails:** $0.045 pharma, $0.028 finance ($0.046 per million input tokens, `eval/prices.yaml`).
- **Infrastructure:** about $12.45 a day running and $4.95 scaled down, from list prices for East US 2 ([exchange-handoff.md](exchange-handoff.md#what-it-costs); the Container Apps meters rechecked on 29 Dec 2026). The infrastructure, not the model, sets the cost per email. Assuming 12,000 emails a working day (1,200 reps sending 10 each) over 230 working days, about 2.8 million a year: about $4,544 a year of infrastructure in one region plus about $123 for the model at the pharma rate, so about $1.70 per 1,000 emails.

## How to run the evaluation

```bash
uv sync --extra azure
az login
export FOUNDRY_ENDPOINT=https://<foundry-resource>.services.ai.azure.com
export DECISION_DEPLOYMENT=<decision-deployment> CHAT_DEPLOYMENT=<gpt-6-luna-deployment>
export OPENAI_DECISIONS_ENDPOINT=https://<resource-in-a-decisions-api-region>.openai.azure.com
uv run python eval/tune.py --pack pharma                        # tuning set only: run the wording, fit the cut-offs
uv run python eval/run.py --pack pharma --model decision --data packs/pharma/test.jsonl --save
uv run python eval/report.py                                    # the tables, from the newest result files
LOAD_LEVELS=1,5,20 LOAD_N=300 uv run python eval/load.py         # throughput; run it inside Azure, not on a laptop
```

`eval/report.py` reads the first run of each model (`*-<pack>-<set>-<model>-run1.json`) and the repeats (`-run2`, `-run3`); `--save` writes a file without the run suffix, so rename it. From Azure: `eval/azure_eval.py` as a Container Apps job in the gateway's environment (`EVAL_DATA=test`), with the gateway's identity. It needs Cognitive Services User on the Foundry resource and Cognitive Services OpenAI Contributor on the Decisions API resource.

Result files keep IDs, routes, probabilities, tokens and timings, not email text; the label-review files also keep each reviewer's one-line reason, which can quote the synthetic email. Files used for this page:

- `eval/results/label-review/` (one file per reviewer and pack, and `comparison.json`)
- `eval/results/2027-01-01T0025Z-pharma-test-keywords.json`, `eval/results/2027-01-01T0025Z-finance-test-keywords.json`, `eval/results/2027-01-01T0025Z-pharma-offers-keywords.json`
- `eval/results/2027-01-01T*-pharma-test-decision-run[1-3].json`, `eval/results/2027-01-01T*-pharma-offers-decision-run[1-3].json`, `eval/results/2027-01-01T*-finance-test-decision-run[1-3].json`
- `eval/results/2027-01-01T*-openai-decisions-run[1-2].json` and `eval/results/2027-01-01T*-chat-run[1-2].json` for the same three sets
- `eval/results/2027-01-01T0026Z-sensitivity-pharma-decision.json`, `eval/results/2026-12-29T0313Z-sensitivity-finance-decision.json`
- `eval/results/2027-01-01T0028Z-adversarial-decision-steps.json`, `eval/results/2027-01-01T0028Z-adversarial-decision.json`, `eval/results/2027-01-01T0030Z-adversarial-openai-decisions.json`, `eval/results/2027-01-01T0033Z-adversarial-chat.json`
- `eval/results/tuning/2027-01-01T0019Z-pharma-rep-email-0.5.json`, `eval/results/tuning/2027-01-01T0020Z-pharma-rep-email-0.5.json` (pharma: the wording run and the fit)
- `eval/results/tuning/2026-12-29T0249Z-finance-rep-email-0.2.json`, `eval/results/tuning/2026-12-29T0252Z-finance-rep-email-0.3.json`
- `eval/results/2026-12-31T0453Z-finance-test-0.3-tuned-decision-azure.json` (the in-Azure finance latency)
- `eval/results/2026-12-29T0740Z-load-capacity-4000.jsonl` and `eval/results/2026-12-29T0627Z-load-capacity-50.jsonl` (throughput)

Older result files in `eval/results/` are runs of the email-type pharma pack kept in `eval/baselines/`.
