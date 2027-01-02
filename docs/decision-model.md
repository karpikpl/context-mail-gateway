# The decision model, and the code around it

The model answers questions. The code decides. This page covers the order of the checks, the questions, the real requests, the cut-offs and what Microsoft documents about the model.

## Order of the checks

| Step | Code | Calls a model? | Can lead to |
| --- | --- | --- | --- |
| 1. Extract | `checker/extract.py` | No | The text a recipient sees: visible HTML, readable attachments. A list of what can't be read |
| 2. Approved text | `checker/approved.py` | No | Return, if an approved block was edited or a claim has no required safety or risk text |
| 3. Reveal | `checker/normalise.py` | No | Undoes base64, quoted-printable, ROT13, look-alike letters, leetspeak, invisible characters, split words; notes each trick |
| 4. Stage 0 | `checker/rules.py`, `checker/check.py` | No | Hold: a pack rule (patient identifier, Social Security number), text addressed to a model, hidden text, an unreadable file or image, a language the check doesn't read, an encoding trick. The model is not called |
| 5. Redaction | `checker/redact.py` | No | Names after a title or before a clinical credential, email addresses, phone numbers and ten-digit IDs become tokens; other names stay (`python -m checker.show_model_input`). It runs before every model call, whichever client is used |
| 6. Decision model | `checker/model.py` | Yes | Probabilities only |
| 7. Routing | `checker/routing.py` | No | Send, return, or hold in one of the pack's queues. Strictest wins |

Approved text goes first because the cheapest email to judge is one that's already approved. Exact blocks are masked as `[APPROVED:<id>]` (in a structured state, as `[APPROVED CLAIM <id> · <medicine>]`), so the model judges only the sender's own words. "Exact" means word for word after undoing what mail clients change on their own (smart quotes, dash types, non-breaking spaces, line wraps, list bullets).

An earlier message quoted under a reply is not the sender's copy of approved text ([checker/quoted.py](../checker/quoted.py)). Three forms are recognised: lines that start with `>`, the line "On <date>, <name> wrote:", and Outlook's block of `From:`, `Sent:`, `To:` and `Subject:` lines with the earlier message under it. For quoted text:

- **Word-for-word blocks still match.** The `>` markers are taken off first, so a quoted approved block is masked like any other.
- **A changed block is not a finding.** A quoted sentence that is close to an approved block is not returned as edited: the recipient may have trimmed the quote, or a mail client reflowed it. It stays unmasked, so the model reads it.
- **The sender's own text decides the safety text.** A claim in the sender's own text needs the required safety or risk text somewhere in the email; a claim that only appears in the quote doesn't.
- **Everything else still runs on it.** The model reads quoted text as part of the email, and the pack's rules and the stage 0 checks run on it.
- **A forward is not a quote.** With a subject that starts with `FW:` or `Fwd:`, or a "Forwarded message" line above the header block, the text is new to the recipient and is checked as the sender's own.

The limit: a sender who types `>` in front of an edited claim, or a made-up "wrote:" line above it, gets past the word-for-word check for that text. The model still reads it and answers the questions on it, and the audit record lists what was treated as quoted, so a reviewer can count how often it happens.

Stage 0 goes before the model because some answers don't need one. A patient's date of birth in a rep's email needs a person, fast, and skipping the model means that text never leaves the environment.

## The questions

Each pack is one folder: `packs/pharma/` and `packs/finance/`. `pack.yaml` holds the questions, cut-offs, routes and the text the rep reads when an email comes back. Changing a category means editing that file, not retraining.

| Pack | Pick-one question | Yes-or-no flags | Routes, least to most strict |
| --- | --- | --- | --- |
| Pharma, a rep to a doctor (Fernhill Pharma, invented) | `own_words`, 5 options, on a [structured state](#structured-state-a-pack-switch) | `answers_medical_question`, `side_effect`; `offers_value` as a flag that stops nothing; `urgency`, a score for queue order | send, return, hold for Medical Information, hold for Compliance, hold for Drug Safety |
| Finance, a broker-dealer's registered rep to a retail customer (Quillfield Securities, invented) | `email_type`, 14 options | `promises_outcome`, `omits_risk`, `selective_performance`, `mentions_complaint`, `off_channel` | send, return, hold for the supervising principal |

The two packs show two designs. The finance pack sends the email as text and asks for its type plus flags, with two cut-offs per check ([cut-offs and routing](#cut-offs-and-routing)). The pharma pack sends a structured state and asks what the rep's own words say; the frozen pharma 0.4 pack in `eval/baselines/` is the email-type design for the same company, kept for the tests.

The pharma pack's `side_effect` question holds an email for Drug Safety when it reports a side effect or a product problem a patient had, in the rep's own words or anywhere in the quoted thread. That is a safety net on outbound mail, not a side-effect intake: reports also reach a company by inbound mail, phone and field reports, which this gateway does not read.

The instructions are short on purpose. A decision model reads the email and one sentence per question and per option. Short isn't the risk; wording is. Microsoft says scores change with how questions and options are phrased or ordered, so the repo measures it (`eval/sensitivity.py`, results in [evaluation.md](evaluation.md#sensitivity-to-wording-and-order)).

### Structured state (a pack switch)

A pack can set `structured_state: true`, as the pharma pack does. The model then reads JSON built by code instead of the email text, as Microsoft suggests for tuning a decision model ("structured or code-enriched state"):

```json
{"how_to_read": "One email a company sales rep is about to send to an external recipient ...",
 "recipient": "external",
 "medicines": {"Product A": {"claims": ["PA-IND-01"], "safety_included": true, "pi_link": true}},
 "rep_own_words": "Hi Dr. [NAME1], [APPROVED CLAIM PA-IND-01 · Product A] [APPROVED SAFETY PA-ISI-01 · Product A] See you Monday.",
 "context_previous_message": "Can Product A be taken with food?"}
```

- `how_to_read`: the reading guide, once (the pack's `state_guide`, else the default in `checker/check.py`). Questions don't repeat it.
- `recipient`: `external` (the pack's `recipient`). The gateway knows the recipient is outside the company, not who they are.
- `medicines`: from the approved blocks in the sender's own text (not quoted mail): claim IDs, whether the medicine's approved safety text is there, and whether its prescribing-information link (the pack's `pi_links`) is a visible link or in the visible text of the sender's own words, not a quoted message (`null` when the pack names none). A block's medicine is its own `drug`, or the pack's `block_drugs` map.
- `rep_own_words`: the sender's whole text, masked and redacted, each block as `[APPROVED CLAIM <id> · <drug>]`, `[APPROVED SAFETY <id> · <drug>]` or `[APPROVED TEXT <id>]`.
- `context_previous_message`: the most recent message quoted under a reply (`checker/quoted.py`), verbatim and redacted, at most 1,500 characters (`PREVIOUS_CHARS`). Older messages are left out; the pack's rules still read the whole email. With the pack's `context_messages: all`, it is the whole quoted thread instead, newest first, at most 6,000 characters (`THREAD_CHARS`), so a side effect reported in an older message of the thread is read too. A sender could write text under a made-up quote header to keep it out of `rep_own_words`; it is still read as context, so a pack that relies on this should check quotes against the real earlier message.

Code, not the model, with a structured state: every medicine with an approved claim must carry its own approved safety text and, when the pack names one, its prescribing-information link (order doesn't matter; hidden text and a link only in a quoted message don't count), else the email goes back (`required-text`). `one_drug_per_email: true` holds approved text for two medicines.

Routing, one line each:

- A choice question with `send_if: {option, at}` and `floor`: send only if P(option) ≥ at; else the strictest other option with P ≥ floor; if none reaches floor, hold.
- A yes-or-no question with `route_if_true`: that route if P(yes) ≥ `hold_at`. With `flag_if_true: <queue>` instead: send, and list the email for that queue if P(yes) ≥ `hold_at` (`flags` in the check record). With both: that route, and the flag in the check record.
- The pack's `urgency_question` (a `score` question; `level_names` name its levels): its most likely level is `urgency` in the check record, for queue order only. `safety_route` sets `urgency` to `safety`. Code adds `event_date`, the first day or date the sender's own words name.

A `score` answer comes back from Microsoft-Decision-1.1 as `{"type": "score", "score": <expected level>, "confidence": ..., "legend": {"0": ...}, "probabilities": {"0": p, "1": p, ...}}` (checked live on 31 Dec 2026); the checker reads `probabilities` and names the levels from `level_names`.

Redaction also replaces a name before a clinical credential ("Nora Quillan, MD", a doctor's signature in a quoted message), and the same full name anywhere else in the email, with one token (`checker/redact.py`).

A yes-or-no question can carry `criteria: {"true": ..., "false": ...}`, sent as the decision model's noul criteria. A question with `report_only: true` is asked and kept but routes nothing. Without these keys a pack works as described above; the finance pack doesn't set them. Tests: `tests/test_structured_state.py` and, for the pharma pack as shipped, `tests/test_pharma_pack.py`.

## The real requests

These are the exact bodies the checker sends, built from the packs by `eval/show_request.py`, with one synthetic email after masking and redaction:

| Pack | Microsoft-Decision-1.1 | Azure OpenAI Decisions API (gpt-6-luna) | Chat with structured output (gpt-6-luna) |
| --- | --- | --- | --- |
| Pharma | [pharma-decision.json](requests/pharma-decision.json) | [pharma-openai-decisions.json](requests/pharma-openai-decisions.json) | [pharma-chat.json](requests/pharma-chat.json) |
| Finance | [finance-decision.json](requests/finance-decision.json) | [finance-openai-decisions.json](requests/finance-openai-decisions.json) | [finance-chat.json](requests/finance-chat.json) |

Microsoft-Decision-1.1 on Foundry, keyless with an Entra token (scope `https://cognitiveservices.azure.com/.default`):

```
POST {endpoint}/providers/microsoft/v1/systemone
{"model": "<deployment>", "state": "<the email, or the structured state as a JSON string>", "questions": {"<id>": {"type": "choice" | "noul" | "score", "instructions": "...", "criteria": {...}}}}
```

`questions` is an object keyed by question ID. A choice question's `criteria` is an object `{option: description}`. The response has `answers` (a probability per option, and `noul` for a yes-or-no question), `model` (the version that answered, kept in the check record) and `usage` (input tokens; output tokens come back as 0 to 4 and there is no output meter). A missing answer is treated as a failed call, not as "no".

The Azure OpenAI Decisions API (`POST {endpoint}/openai/v1/decisions`) takes the same idea with `predicate` and `choice` questions and returns `answers` in order, or a `refusal` per question. The client here doesn't ask it a `score` question, which sets queue order only. It isn't offered in East US 2, so the comparison runs it on a second resource in East US. The role `Cognitive Services OpenAI User` lacks its data action (`.../OpenAI/decisions/write`); `Cognitive Services OpenAI Contributor` has it.

The chat comparison sends the same questions and criteria as a system prompt, the email in `<email>` tags marked as data, and a strict JSON schema with one number per option. Probabilities that don't add up to 1 are normalised; anything else that doesn't fit is a parse failure.

## Cut-offs and routing

For the email-type design (the finance pack), `checker/routing.py` sends an email back to the rep only when the check is sure, and holds close calls for a person:

1. **Email type.** If no type reaches `accept_threshold`, hold: unsure means a person looks. If the top type is a return type, it returns only at or above that question's `return_at`; below it, hold.
2. **Flags that can return an email** (finance: a promise, missing risk, selective performance) have two cut-offs. At or above `return_at`, return with Flagged, Why and Fix. From `hold_at` up to `return_at`, hold. Below `hold_at`, nothing.
3. **Flags that need a person** (an unapproved use, an offer of value, a complaint, an off-channel request) have one cut-off, `hold_at`. At or above it, hold.

Then the strictest route wins, with one exception: a close call gives way to a sure return, so the rep gets the fix without waiting for a reviewer. A hold for a finding that needs a person always wins. The cut-offs and the wording were tuned together on the tuning sets and frozen: finance as pack version 0.3, pharma as 0.5 ([evaluation.md](evaluation.md#tuning-on-the-tuning-sets-only)).

The pharma pack routes as listed under [structured state](#structured-state-a-pack-switch): it sends only when P(nothing about a medicine) is at least 0.75, else the strictest other answer at or above 0.40 decides (a statement goes back to the rep; a comparison or a risk played down is held for Compliance); an answered medical question at or above 0.40 is held for Medical Information, a side effect at or above 0.50 for Drug Safety, and an offer of value at or above 0.40 is sent with a flag for Compliance in its audit record. A statement about a medicine goes back without a second cut-off, so a rep who disagrees can appeal the return to a reviewer ([officer-api.md](officer-api.md#post-apiappeals)).

## What Microsoft documents, and what it doesn't

From the Learn page for Microsoft-Decision-1.1 ("Deploy and use Microsoft-Decision-1.1 in Microsoft Foundry", updated 8 Dec 2026): three question types (`noul`, `choice`, `score`), no free text or rationale, generally available, Data Zone and Global deployments, and a list of preferred regions; requests to other regions are routed to a preferred one. Known limits it lists: scores change with phrasing and order, calibration is strongest on familiar task types, and as a filter it can miss subtle content or flag benign content.

Not documented: calibration numbers, latency, accuracy on any compliance task, adversarial robustness. The price is in the Azure Retail Prices API (meter "Decision 1.1 DZ 1M Tokens", USD 0.046 per million tokens in US Data Zone regions, read 28 Dec 2026), not on the public pricing page. So every number about the model in this repo is measured here, on synthetic data: [evaluation.md](evaluation.md).

## Mock mode

`MODEL=mock` swaps the model for a short cue list. It lets the gateway, the tests and the evals run with no Azure access. It is not a model and its numbers say nothing about one.
