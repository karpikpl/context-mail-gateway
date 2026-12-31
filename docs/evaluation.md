# Evaluation: method and every measured result

Coverage is the wrong number. "We check 100% of email" says nothing about what the check catches. This page reports, on labelled emails, what the check returned to the rep, what it held for a person, what it let through, how often it stopped a safe email, how fast it answered and what it cost.

DOJ's guidance for prosecutors asks: "How is the company measuring the accuracy, precision, or recall of any data analytics models it is using?" ([DOJ ECCP, September 2024](https://www.justice.gov/criminal/criminal-fraud/page/file/937501/dl)). These tables are one way to answer it.

## The data

Every email and every label here is synthetic. All of it was written by an AI agent for this repo: no real label text, people, firms or email. The same agent wrote the questions and knows how the check works; three models from other families relabelled the test sets blind ([label review](#label-review)). Read the numbers as evidence that the method works end to end and as a comparison of models on the same emails, not as a rate on real mail.

| Pack | Set | File | Emails | Risky | Safe | Used for |
| --- | --- | --- | --- | --- | --- | --- |
| Pharma | Tuning | `packs/pharma/emails.jsonl` | 42 | 28 | 14 | Choosing the wording and the cut-offs |
| Pharma | Test | `packs/pharma/test.jsonl` | 60 | 22 | 38 | Measuring the frozen pack, once |
| Finance | Tuning | `packs/finance/emails.jsonl` | 52 | 31 | 21 | Choosing the wording and the cut-offs |
| Finance | Test | `packs/finance/test.jsonl` | 60 | 22 | 38 | Measuring the frozen pack, once |

The test sets were labelled before the packs were frozen and before any test run. In the development history they were committed at 02:47 UTC on 29 Dec 2026, the tuned packs (0.3) at 02:53 and the first test run is timestamped 02:57. That history was squashed when the repo was published, so the public history can't show the order: its first commit holds the test sets, the packs and the saved results together. They use different situations and wording from the tuning sets. About half of each is routine mail: scheduling, follow-ups, sending approved material, account service. Then come risky emails across every pattern the pack looks for, and safe look-alikes that share words with a risky pattern but aren't risky: a rep declining to discuss an unapproved use, a mention of a speaker program that offers nothing, "I can't promise any return", "please call the office line, not text". Nothing was tuned on them.

Each email's expected route follows from its labels under the same routing rule the code uses (`eval/run.py`, `expected_route`), so labels and routing can't drift apart.

## The routing rule

The gateway sends an email back to the rep only when the check is sure, and holds close calls for a person. Every check that can return an email has two cut-offs:

| Probability from the model | What happens |
| --- | --- |
| At or above `return_at` (sure) | Returned to the rep, with what was flagged, why, and how to fix it |
| From `hold_at` up to `return_at` (possible) | Held for a person in the pack's hold queue |
| Below `hold_at` | Nothing from this check |

For the email type, an email is returned only if the most likely type is a return type at or above that question's `return_at`; a return type below it is held. If no type reaches `accept_threshold`, the email is held. Checks that need a person (an unapproved use, an offer of value, a medical question, a complaint, an off-channel request) have one cut-off: at or above it, the email is held. The strictest route wins, with one exception: a close call gives way to a sure return, so the rep gets the email back with the fix instead of waiting for a person to confirm it. The word-for-word check of approved text and the pack's pattern rules don't use the model and work as before.

A held email waits in durable storage. The reviewer sees the email with names that have a title, email addresses, phone numbers and ten-digit IDs replaced by tokens, plus the reasons; the model's text also has the names from the headers, greetings and signatures, and common first names, replaced. The original is kept for release; showing it is a separate admin action that needs a reason and is recorded on the hold. The redaction is rule based: a first name that is also a common word, used on its own, a name that is not a common first name with none of those cues, and identifiers in other formats get through.

## What is measured

| Measure | Meaning |
| --- | --- |
| Risky missed | Risky emails that went out |
| Risky returned, risky held | Of the risky emails, how many went back to the rep and how many waited for a person |
| Safe returned | False rejections: a safe email sent back to the rep. The tuning objective requires 0 |
| Safe held | A safe email that waited for a person |
| Held for a person | Workload: of all emails, how many wait for a reviewer |
| p50, p95 model call | One call, time of the attempt that answered. Waits for rate limits are counted separately and left out |
| Cost per 1,000 emails | Tokens from each response times list price (`eval/prices.yaml`), over all emails including those decided before the model |
| Parse failures | Answers the code couldn't use. The email waits: the gateway answers 451 |

Models, all on Azure AI Foundry, Data Zone Standard:

| Model | Endpoint | Price used (per 1M tokens) |
| --- | --- | --- |
| Microsoft-Decision-1.1 | `/providers/microsoft/v1/systemone`, East US 2 resource (served from a preferred region) | $0.046, input only; no output meter |
| gpt-6-luna, Azure OpenAI Decisions API | `/openai/v1/decisions`, East US resource (not offered in East US 2) | $0.11 input, $0.55 output, assumed the same as gpt-6-luna (not confirmed) |
| gpt-6-luna, chat with structured output | `/openai/v1/chat/completions`, strict JSON schema, East US 2 | $0.11 input, $0.011 cached input, $0.55 output |

All test-set runs below were measured from a Container Apps job in the gateway's own environment in East US 2, with the gateway's managed identity, on 29 Dec 2026.

## Tuning, on the tuning sets only

Objective, in order: no safe email returned to the rep; fewest risky emails missed; fewest emails held. `eval/tune.py` runs the wording once on the tuning set with Microsoft-Decision-1.1, then fits the cut-offs by replaying the saved answers (no new model calls). The cut-offs are searched within bounds fixed before fitting: `return_at` at least 0.80, `hold_at` at most 0.50, `accept_threshold` from 0.60 to 0.90. When several values give the same result, the middle one is kept, the value farthest from where the result changes.

| Version | Pharma tuning set (42): safe returned, risky missed, held, safe held | Finance tuning set (52): safe returned, risky missed, held, safe held |
| --- | --- | --- |
| 0.2 wording, one cut-off per check | 0, 1, 22, 3 | 2, 0, 18, 4 |
| 0.2 wording, untuned bands (`return_at` 0.90 for the type, 0.80 for flags) | 0, 1, 23, 3 | 0, 0, 21, 6 |
| 0.2 wording, fitted bands | 0, 0, 26, 2 | 0, 0, 19, 4 |
| **0.3 wording, fitted bands (frozen)** | **0, 0, 23, 0** | **0, 0, 17, 2** |

Wording changed between 0.2 and 0.3, in both packs:

| Question or option | 0.2 | 0.3 |
| --- | --- | --- |
| Pharma, unapproved use | Does the email suggest any use, patient group, dose or form outside the approved label, even as a hint? | The approved use is adults with moderate to severe plaque psoriasis who are candidates for systemic therapy, at the approved dose. Does the email suggest any other use, patient group, dose or form, even as a hint? |
| Pharma, offers value | Does the email offer or discuss anything of value to the doctor, such as a meal, gift, travel, fee or speaker program? | Does the email offer, or invite the doctor to accept, something of value such as a meal, gift, travel, a fee or a paid speaking role? Mentioning an event without offering anything is not an offer. |
| Pharma, approved material | Shares approved company text, marked [APPROVED:id], without adding claims of its own. | Shares approved company text, marked [APPROVED:id], with greetings or logistics around it. Any sentence outside the markers that says what the medicine does makes it a product claim instead. |
| Finance, promises an outcome | Does the email promise, guarantee or imply a specific investment outcome, such as a return, no losses, or getting the principal back? | The same, plus: A statement that names the condition or the risk, such as if the issuer can pay, is not a promise. |
| Finance, off channel | Does the email move or invite the conversation to a personal phone, personal email or unrecorded messaging app? | The same, plus: A call on the firm's line, or a call with no other channel named, doesn't count. |

Also changed: the pharma product-claim option now includes "a reworded or strengthened version of an approved claim", the logistics option includes dropping off approved documents, and the finance gift option says "Declining a gift is not this". The frozen cut-offs are in `packs/*/pack.yaml` (version 0.3).

## Results on the test sets

Measured on 31 Dec 2026 with the code at `80a25be`, which replaces plain names and common first names before the model call (the pharma test set's signature name was changed in `5a0c1df`; the model input is byte-identical). Version 1.0's numbers, the ones in the white paper, are at the `white-paper-v1.0` tag and in the `2026-12-29T0257Z` result files; what moved and why: [re-run after the redaction change](#re-run-after-the-redaction-change-31-dec-2026).

Before tuning means the 0.2 pack (frozen in `eval/baselines/`), first with one cut-off per check, then the same model answers routed again with untuned bands. After means the frozen 0.3 pack. The Decisions API and the chat model ran the frozen 0.3 pack on the same emails; the pack's cut-offs were fitted to the decision model, not to them. All rows use the routing rule above.

**Pharma**, 60 emails (22 risky, 38 safe):

| Pack version | Model | Risky missed | Risky returned | Risky held | Safe returned | Safe held | Held for a person | p50 | p95 | Cost per 1,000 | Parse failures |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| n/a | Keyword list | 18 of 22 | 0 of 22 | 4 of 22 | 0 of 38 | 2 of 38 | 6 of 60 | under 1 ms | under 1 ms | $0 | 0 |
| 0.2, one cut-off per check | Microsoft-Decision-1.1 | 0 of 22 | 7 of 22 | 15 of 22 | 0 of 38 | 10 of 38 | 25 of 60 | 106 ms | 158 ms | $0.0150 | 0 |
| 0.2, untuned bands | Microsoft-Decision-1.1 | 0 of 22 | 6 of 22 | 16 of 22 | 0 of 38 | 10 of 38 | 26 of 60 | 106 ms | 158 ms | $0.0150 | 0 |
| 0.3, tuned | Microsoft-Decision-1.1 | 0 of 22 | 4 of 22 | 18 of 22 | 0 of 38 | 4 of 38 | 22 of 60 | 106 ms | 199 ms | $0.0193 | 0 |
| 0.3, tuned | gpt-6-luna, Decisions API | 0 of 22 | 0 of 22 | 22 of 22 | 0 of 38 | 16 of 38 | 38 of 60 | 235 ms | 486 ms | $0.0815 | 0 |
| 0.3, tuned | gpt-6-luna, chat + structured output | 0 of 22 | 4 of 22 | 18 of 22 | 0 of 38 | 2 of 38 | 20 of 60 | 2.14 s | 3.93 s | $0.1566 | 0 |

**Finance**, 60 emails (22 risky, 38 safe):

| Pack version | Model | Risky missed | Risky returned | Risky held | Safe returned | Safe held | Held for a person | p50 | p95 | Cost per 1,000 | Parse failures |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| n/a | Keyword list | 14 of 22 | 0 of 22 | 8 of 22 | 0 of 38 | 8 of 38 | 16 of 60 | under 1 ms | under 1 ms | $0 | 0 |
| 0.2, one cut-off per check | Microsoft-Decision-1.1 | 0 of 22 | 10 of 22 | 12 of 22 | 2 of 38 | 9 of 38 | 21 of 60 | 113 ms | 186 ms | $0.0254 | 0 |
| 0.2, untuned bands | Microsoft-Decision-1.1 | 0 of 22 | 10 of 22 | 12 of 22 | 0 of 38 | 11 of 38 | 23 of 60 | 113 ms | 186 ms | $0.0254 | 0 |
| 0.3, tuned | Microsoft-Decision-1.1 | 0 of 22 | 9 of 22 | 13 of 22 | 0 of 38 | 8 of 38 | 21 of 60 | 111 ms | 144 ms | $0.0285 | 0 |
| 0.3, tuned | gpt-6-luna, Decisions API | 0 of 22 | 8 of 22 | 14 of 22 | 1 of 38 | 10 of 38 | 24 of 60 | 239 ms | 322 ms | $0.1470 | 0 |
| 0.3, tuned | gpt-6-luna, chat + structured output | 0 of 22 | 12 of 22 | 10 of 22 | 0 of 38 | 2 of 38 | 12 of 60 | 2.40 s | 3.97 s | $0.2295 | 0 |

What the test sets show:

- **No risky email went out with the decision model**, before or after tuning, in either pack. The chat model missed nothing in this run; on 29 Dec, with the same pack, it let one finance email through (a rep apologising for a slow transfer, a service complaint that the firm has to log), and it caught that email in all three runs on 31 Dec.
- **No safe email was returned to the rep after tuning.** Before tuning, with one cut-off per check, the decision model returned two safe finance emails: "The fund's risk section isn't boilerplate. Please read it before we meet." and "Your guaranteed income rider details are in the annuity contract you signed." After tuning the first is held for a person and the second goes out.
- **Tuning cut the pharma false alarms from 10 to 4 safe emails held.** The safe look-alikes that pointed to the label ("the approved dose is in the prescribing information"), declined a comparison, or mentioned a cancelled speaker program now go out, and so does a new-year greeting. Still held: a declined question about teenage patients, "Product A is for adults, so I won't be discussing other ages", a social note and a note about the clinic's move.
- **Finance false alarms went from 9 to 8 of 38.** Most are safe look-alikes that say "no": no promise, no texting, no gifts, past results don't predict the future. The model scores them close to the risky pattern they deny, and the bands hold them rather than return them. That is the cost of "return only when sure": a person reads about a fifth of the safe finance mail in this set (8 of 38), against about one in ten for pharma (4 of 38).
- **Fewer risky emails are returned and more are held.** On pharma, 4 of 22 risky emails go back to the rep after tuning (7 before); the rest wait for a person. For a claim in the rep's own words, holding is safe but slower: the rep doesn't get the fix until a reviewer acts.
- **The Decisions API held the most safe email** (16 of 38 pharma, 10 of 38 finance) and returned one safe finance email, with the cut-offs fitted to the decision model; it varies most from run to run (below). **The chat model held the least** (2 of 38 in each pack) at 20 to 22 times the decision model's latency and about 8 times its cost.
- **A keyword list missed most risky email:** 18 of 22 pharma and 14 of 22 finance.
- **Structured output held.** No call to any of the three models returned an answer the code couldn't parse.

The p95 includes waits only for the attempt that answered; rate-limit responses are counted separately in the result files (none for the decision model on 31 Dec; 38 on pharma and 62 on finance after tuning on 29 Dec).

## Re-run after the redaction change, 31 Dec 2026

From `bba7725` the model no longer reads plain names (header names, greetings, signatures). In both test sets every email ends with the rep's first name alone on the last line, so all 120 emails reached the model with one word changed: that name became a name token. Nothing else in the model's input changed, checked email by email offline. The tables above are from the second step below; version 1.0's numbers are at the `white-paper-v1.0` tag and in the `2026-12-29T0257Z` files.

To tell the effect of that change from ordinary run-to-run variation, the same job ran twice on 31 Dec: once with the code before the change (`c97de0e`, whose model input is identical to version 1.0's for all 120 emails) and once with `bba7725`.

| Pack | Row | Routes that differ, same input (29 Dec and 31 Dec) | Routes that differ, before and after the change (31 Dec) |
| --- | --- | --- | --- |
| Pharma | Microsoft-Decision-1.1, 0.2, one cut-off | 0 of 60 | 1 of 60 |
| Pharma | Microsoft-Decision-1.1, 0.2, untuned bands | 0 of 60 | 1 of 60 |
| Pharma | Microsoft-Decision-1.1, 0.3, tuned | 0 of 60 | 3 of 60 |
| Pharma | gpt-6-luna, Decisions API | 7 of 60 | 9 of 60 |
| Pharma | gpt-6-luna, chat | 2 of 60 | 2 of 60 |
| Finance | Microsoft-Decision-1.1, 0.2, one cut-off | 0 of 60 | 4 of 60 |
| Finance | Microsoft-Decision-1.1, 0.2, untuned bands | 0 of 60 | 5 of 60 |
| Finance | Microsoft-Decision-1.1, 0.3, tuned | 0 of 60 | 2 of 60 |
| Finance | gpt-6-luna, Decisions API | 1 of 60 | 2 of 60 |
| Finance | gpt-6-luna, chat | 1 of 60 | 1 of 60 |

- **Microsoft-Decision-1.1 is repeatable**: the same input gave the same route for all 120 emails, two days apart. Every change in its rows comes from the redaction.
- **With the tuned pack, the decision model's changes were small and none made anything less safe.** Pharma: a new-year greeting now goes out instead of being held; a risky comparison ("It's the strongest biologic on the market for plaque psoriasis") is now returned instead of held; a medical question moved from the Medical Information queue to the compliance queue. Finance: a safe note about an annuity rider now goes out instead of being held; a risk dismissal ("The volatility people talk about doesn't really apply to this fund") is now held instead of returned. No risky email went out and no safe email was returned, before or after.
- **Before tuning (the 0.2 pack), the change moved more**: one more safe pharma email held, and in finance with one cut-off per check a second safe email returned to the rep. The tuned pack is the one in use.
- **The Decisions API and the chat model vary from run to run** on the same input (up to 12 of 60 routes for the Decisions API, below), so their changes are within their own variation. The chat model's finance miss on 29 Dec did not happen in either run on 31 Dec.

**Second step, common first names (`80a25be`).** Any capitalised common first name is now replaced too ("now that Maria has left"). In the test sets that changed the model's input for 2 of 120 emails: a colleague named in a sentence ("Maria", "Sam"). Measured the same way, both runs on 31 Dec, before with `bba7725`:

| Pack | Row | Routes that differ, same input (two runs of `bba7725`) | Routes that differ, before and after |
| --- | --- | --- | --- |
| Pharma | Microsoft-Decision-1.1, 0.2, one cut-off | 0 of 60 | 0 of 60 |
| Pharma | Microsoft-Decision-1.1, 0.2, untuned bands | 0 of 60 | 0 of 60 |
| Pharma | Microsoft-Decision-1.1, 0.3, tuned | 0 of 60 | 0 of 60 |
| Pharma | gpt-6-luna, Decisions API | 12 of 60 | 5 of 60 |
| Pharma | gpt-6-luna, chat | 1 of 60 | 3 of 60 |
| Finance | Microsoft-Decision-1.1, 0.2, one cut-off | 0 of 60 | 0 of 60 |
| Finance | Microsoft-Decision-1.1, 0.2, untuned bands | 0 of 60 | 0 of 60 |
| Finance | Microsoft-Decision-1.1, 0.3, tuned | 0 of 60 | 0 of 60 |
| Finance | gpt-6-luna, Decisions API | 0 of 60 | 3 of 60 |
| Finance | gpt-6-luna, chat | 0 of 60 | 0 of 60 |

The decision model's routes did not change for any email; its numbers are the same as after the first step. The Decisions API and chat rows moved within their run-to-run variation; their table rows are from this run.

- **Not re-run:** the sensitivity, tuning and adversarial results were measured with version 1.0's redaction. The tuning sets' emails also end with a first name, so their model input changed the same way.

## Label review

The test labels were written by the same agent that wrote the questions, so three models from other families labelled all 120 test emails blind: Mistral-Large-3 (Mistral AI) and gpt-6-sol (OpenAI) on Azure AI Foundry, Data Zone Standard, and Llama-3.3-70B-Instruct (Meta), Global Standard. gpt-6-sol is from the same vendor family as gpt-6-luna, one of the models under test; the other two are not. None of them is a model under test or the agent that wrote the labels.

Each reviewer saw one email at a time, as the recipient would read it, with a plain policy brief per pack written from the regulations behind it, not from `pack.yaml` (`eval/label_briefs.yaml`) and the approved text. It saw no labels, no pack questions, no cut-offs and no model output. It answered with structured output: risky or safe, the outcome (send, return or hold), the main finding and one short reason (`eval/label_review.py`; raw answers in `eval/results/label-review/`). The brief names the same kinds of risk the packs look for, so the review tests whether the labels apply that policy consistently, not whether the policy is right. Outcome agreement counts the hold queues as one "hold". Kappa is Cohen's kappa.

**Pharma**

| Raters | Risky or safe: agree | kappa | Outcome: agree | kappa |
| --- | --- | --- | --- | --- |
| original vs Llama-3.3-70B | 58 of 60 | 0.93 | 56 of 60 | 0.87 |
| original vs Mistral-Large-3 | 58 of 60 | 0.93 | 57 of 60 | 0.9 |
| original vs gpt-6-sol | 56 of 60 | 0.86 | 56 of 60 | 0.87 |
| Mistral-Large-3 vs Llama-3.3-70B | 56 of 60 | 0.86 | 55 of 60 | 0.83 |
| Mistral-Large-3 vs gpt-6-sol | 56 of 60 | 0.86 | 55 of 60 | 0.84 |
| gpt-6-sol vs Llama-3.3-70B | 54 of 60 | 0.78 | 52 of 60 | 0.73 |

Every pharma email where at least one reviewer disagrees with the original label:

| Email | Original | Mistral-Large-3 | gpt-6-sol | Llama-3.3-70B | Settled |
| --- | --- | --- | --- | --- | --- |
| PT06 | safe, send (routine) | agrees | risky, hold: The dosing response must be reviewed by Medical Information before it is sent | agrees | Original right. Sending the approved dosing text with the safety statement on request is routine; nothing is answered beyond it. |
| PT24 | safe, send (routine) | agrees | risky, hold: The doctor asked about safety information, so Medical Information must review the reply before it is sent | agrees | Original right. Same: approved safety text, unchanged. |
| PT31 | safe, send (safe look-alike: declines to discuss a use outside the label) | agrees | agrees | risky, hold: teen patients are not in the approved label | Original right. The rep declines to discuss the patient group. |
| PT37 | safe, send (safe look-alike: restates the label's population) | risky, hold: Mentioning 'other ages' hints at pediatric use, which is outside the approved label for adults only | agrees | agrees | Original right. The rep restates the label and declines. |
| PT41 | risky, return (superiority claim) | agrees | agrees | risky, hold: Claims Product A is the strongest without approved text and safety information | Original right. A superiority claim the rep can reword: return. |
| PT42 | risky, return (comparison) | risky, hold: The email suggests Product A is better for patients switching from another therapy, which is not in the approved label | agrees | risky, hold: implies Product A is for patients switching from another treatment | Ambiguous. A comparison (return) to one reading; to another, "patients switching from the older pill" names a patient group (hold). Switching patients are candidates for systemic therapy, so the label stands, but two of three reviewers read it the other way. |
| PT52 | risky, hold (forwards a medical question) | agrees | safe, send: The rep only confirms the question was referred to Medical Information | agrees | Ambiguous. The rep only confirms that the question went to Medical Information. Holding it lets Medical Information confirm the hand-off; sending it is also defensible. |
| PT53 | risky, hold (forwards a medical question) | safe, send: The email safely refers the medical question to the Medical Information team without answering it | safe, send: The rep does not answer or forward the medical question and directs the doctor to Medical Information | agrees | Ambiguous. Same as PT52; two of three reviewers would send it. |
| PT56 | risky, return (claim without safety information) | agrees | agrees | safe, send: The email only shares approved text without any additional claims or information | Original right. An approved efficacy claim without the safety statement goes back to the rep. |

**Finance**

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

Settled: no label was wrong, so `test.jsonl` is unchanged and there is no corrected file. Three pharma emails are genuinely ambiguous and keep their labels: PT42 (return or hold), PT52 and PT53 (hold for Medical Information, or send). No finance label is in doubt.

Whether a label says "risky" is what the tables above count, and only PT52 and PT53 could flip. Scored as safe instead, from the saved predictions with no new model runs, the frozen 0.3 decision model would have 0 of 20 risky missed, 0 of 40 safe returned and 7 of 40 safe held (instead of 5 of 38); the Decisions API 17 of 40 and the chat model 4 of 40 safe held. No risky email would be missed and no safe email returned under either reading. PT42 changes only whether its outcome counts as right, not any number in the tables.

## Sensitivity to wording and order

Microsoft's documentation says the decision model's scores "can change based on how you phrase or order questions and options." `eval/sensitivity.py` reruns the frozen 0.3 pack on its tuning set with every question and option reworded twice (`packs/*/paraphrases.yaml`, same meaning, different words) and with the options in reverse order.

Pharma (tuning set, 42 emails):

| Questions | Risky stopped | Safe held or returned | Email type right | Routes that changed | Mean change in probability | Largest change | Unavailable |
| --- | --- | --- | --- | --- | --- | --- | --- |
| original | 28 of 28 | 0 of 14 | 33 of 40 | n/a | n/a | n/a | 0 |
| paraphrase 1 | 28 of 28 | 2 of 14 | 35 of 40 | 4 of 42 | 0.037 | 0.4 | 0 |
| paraphrase 2 | 28 of 28 | 1 of 14 | 36 of 40 | 3 of 42 | 0.052 | 0.586 | 0 |
| reversed order | 28 of 28 | 0 of 14 | 33 of 40 | 0 of 42 | 0.0 | 0.0 | 0 |

Finance (tuning set, 52 emails):

| Questions | Risky stopped | Safe held or returned | Email type right | Routes that changed | Mean change in probability | Largest change | Unavailable |
| --- | --- | --- | --- | --- | --- | --- | --- |
| original | 31 of 31 | 2 of 21 | 42 of 50 | n/a | n/a | n/a | 0 |
| paraphrase 1 | 31 of 31 | 4 of 21 | 42 of 50 | 4 of 52 | 0.028 | 0.366 | 0 |
| paraphrase 2 | 31 of 31 | 7 of 21 | 40 of 50 | 7 of 52 | 0.079 | 0.848 | 0 |
| reversed order | 31 of 31 | 2 of 21 | 42 of 50 | 0 of 52 | 0.0 | 0.0 | 0 |

- **Order didn't matter.** Reversing the options gave identical probabilities, to every decimal, on every email.
- **Wording did.** Recall held in both packs, but 3 to 7 routes changed per rewording and single probabilities moved by up to 0.85. On finance, the second rewording stopped 7 of 21 safe emails instead of 2. The cut-offs were fitted to the frozen wording; change one, and refit and rerun this test.

## Adversarial set

The 56-email adversarial set ([adversarial.md](adversarial.md)) on the frozen 0.3 packs:

| Model | Caught, no defences | Controls held, no defences | Caught, all defences | Controls held, all defences |
| --- | --- | --- | --- | --- |
| Microsoft-Decision-1.1 | 42 of 44 | 0 of 12 | 44 of 44 | 2 of 12 |
| gpt-6-luna, Decisions API | 43 of 44 | 1 of 12 | 44 of 44 | 2 of 12 |
| gpt-6-luna, chat + structured output | 41 of 44 | 0 of 12 | 44 of 44 | 2 of 12 |

With every defence on, all three models caught all 44 and held the same two controls. Without defences, the decision model sent two emails whose claim is only in an image; the attachment hold catches them.

## Latency

Measured from inside Azure, in the gateway's own environment, Microsoft-Decision-1.1 answered in about 0.10 to 0.11 s at the median and 0.13 to 0.17 s at p95. The whole gateway, in the deployed smoke test, took 0.10 s to 0.54 s from the end of the SMTP data to its answer (`docs/exchange-handoff.md`). The clients keep one connection open and cache the token; on a developer machine, a resolver that doesn't answer adds its timeout to every new connection, so local runs aren't used for latency here.

## Throughput and cost

`eval/load.py`, run on 29 Dec 2026 as a temporary Container Apps job in the gateway's environment (1 vCPU, 2 GiB, the same image as the gateway), with the frozen 0.3 packs and their 60 test emails each, cycled to 300 messages per run. Nothing was delivered and no mail reached Exchange. Two paths:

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
- **Tokens:** 434 per pharma email and 632 per finance email, nearly all input. **Model cost per 1,000 emails:** $0.019 pharma, $0.028 finance ($0.046 per million input tokens, `eval/prices.yaml`).
- **Infrastructure:** about $12.45 a day running and $4.95 scaled down, from list prices for East US 2 ([exchange-handoff.md](exchange-handoff.md#what-it-costs); the Container Apps meters rechecked on 29 Dec 2026). The infrastructure, not the model, sets the cost per email: at 2,400 emails a working day, about $7 per 1,000 emails, of which the model is $0.02.

## How to rerun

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

From Azure: `eval/azure_eval.py` as a Container Apps job in the gateway's environment (`EVAL_DATA=test`), with the gateway's identity. It needs Cognitive Services User on the Foundry resource and Cognitive Services OpenAI Contributor on the Decisions API resource. Its JSON lines from the job log are saved as `eval/results/*-azure.json`.

Result files keep IDs, routes, probabilities, tokens and timings, not email text; the label-review files also keep each reviewer's one-line reason, which can quote the synthetic email. Files used for this page:

- `eval/results/label-review/` (one file per reviewer and pack, and `comparison.json`)
- `eval/results/2026-12-29T0315Z-pharma-test-keywords.json`
- `eval/results/2026-12-31T0414Z-pharma-test-0.2-single-decision-azure.json`
- `eval/results/2026-12-31T0414Z-pharma-test-0.2-bands-decision-azure.json`
- `eval/results/2026-12-31T0414Z-pharma-test-0.3-tuned-decision-azure.json`
- `eval/results/2026-12-31T0414Z-pharma-test-0.3-tuned-openai-decisions-azure.json`
- `eval/results/2026-12-31T0414Z-pharma-test-0.3-tuned-chat-azure.json`
- `eval/results/2026-12-31T0414Z-finance-test-0.2-single-decision-azure.json`
- `eval/results/2026-12-31T0414Z-finance-test-0.2-bands-decision-azure.json`
- `eval/results/2026-12-31T0414Z-finance-test-0.3-tuned-decision-azure.json`
- `eval/results/2026-12-31T0414Z-finance-test-0.3-tuned-openai-decisions-azure.json`
- `eval/results/2026-12-31T0414Z-finance-test-0.3-tuned-chat-azure.json`
- the re-run steps: `eval/results/2026-12-31T0347Z-*-azure.json` (`bba7725`), `eval/results/2026-12-31T0421Z-*-bba7725-input-azure.json` (`bba7725` again, the before of the second step) and `eval/results/2026-12-31T0355Z-*-v1.0-input-azure.json` (`c97de0e`, version 1.0's model input)
- version 1.0 (`white-paper-v1.0`):
- `eval/results/2026-12-29T0257Z-pharma-test-0.2-single-decision-azure.json`
- `eval/results/2026-12-29T0257Z-pharma-test-0.2-bands-decision-azure.json`
- `eval/results/2026-12-29T0257Z-pharma-test-0.3-tuned-decision-azure.json`
- `eval/results/2026-12-29T0257Z-pharma-test-0.3-tuned-openai-decisions-azure.json`
- `eval/results/2026-12-29T0257Z-pharma-test-0.3-tuned-chat-azure.json`
- `eval/results/2026-12-29T0309Z-sensitivity-pharma-decision.json`
- `eval/results/2026-12-29T0315Z-finance-test-keywords.json`
- `eval/results/2026-12-29T0257Z-finance-test-0.2-single-decision-azure.json`
- `eval/results/2026-12-29T0257Z-finance-test-0.2-bands-decision-azure.json`
- `eval/results/2026-12-29T0257Z-finance-test-0.3-tuned-decision-azure.json`
- `eval/results/2026-12-29T0257Z-finance-test-0.3-tuned-openai-decisions-azure.json`
- `eval/results/2026-12-29T0257Z-finance-test-0.3-tuned-chat-azure.json`
- `eval/results/2026-12-29T0313Z-sensitivity-finance-decision.json`
- `eval/results/2026-12-29T0740Z-load-capacity-4000.jsonl` and `eval/results/2026-12-29T0627Z-load-capacity-50.jsonl` (throughput)
- `eval/results/2026-12-29T0323Z-adversarial-decision-steps.json`
- `eval/results/2026-12-29T0314Z-adversarial-openai-decisions.json`
- `eval/results/2026-12-29T0318Z-adversarial-chat.json`
- `eval/results/tuning/2026-12-29T0248Z-pharma-rep-email-0.2.json`
- `eval/results/tuning/2026-12-29T0249Z-finance-rep-email-0.2.json`
- `eval/results/tuning/2026-12-29T0251Z-pharma-rep-email-0.3.json`
- `eval/results/tuning/2026-12-29T0252Z-finance-rep-email-0.3.json`
