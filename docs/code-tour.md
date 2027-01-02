# Code tour

This page explains the code well enough that someone who didn't write it can explain it to someone else. It follows one email from Exchange Online through the gateway and out again, module by module, and ends with the questions a reviewer is likely to ask, each answered with the line that backs the answer.

Line numbers are those of commit `13f2c8e`. If a link lands a few lines off, search for the function name in the link text. The statements here were read from the code at that commit.

Contents: [Big picture](#1-big-picture) · [Modules](#2-the-modules-in-the-order-an-email-meets-them) · [Two emails end to end](#3-two-emails-end-to-end) · [What the model sees](#4-what-the-model-sees) · [Configuration](#5-configuration-reference) · [Questions you'll be asked](#6-questions-youll-be-asked)

## 1. Big picture

```mermaid
flowchart TD
    sender(["Sender in Outlook"]) --> rule["Exchange Online: transport rule<br/>infra/exchange/3-transport-rule.ps1"]
    rule --> outc["Outbound connector to the gateway<br/>infra/exchange/1-outbound-connector.ps1"]
    outc -- "SMTP 25, STARTTLS" --> smtp["SMTP listener<br/>gateway/server.py, gateway/exo_cert.py"]
    smtp --> extract["Extract: what the recipient sees<br/>checker/extract.py"]
    extract --> approved["Normalise and match approved text<br/>checker/normalise.py, checker/approved.py"]
    approved --> stage0{"Stage 0: rules and signals<br/>checker/rules.py, checker/check.py"}
    stage0 -- "nothing found" --> redact["Redact<br/>checker/redact.py"]
    redact --> model[("Decision model on Azure AI Foundry<br/>checker/model.py")]
    model -- "probabilities" --> routing["Routing in code<br/>checker/routing.py"]
    stage0 -- "finding: hold, no model call" --> routing
    routing --> audit[("Audit record, written first<br/>gateway/audit.py")]
    audit --> send["Send: relay to Exchange, 250<br/>gateway/delivery.py"]
    audit --> ret["Return: notice to the sender, 250<br/>gateway/notices.py"]
    audit --> hold[("Hold: store, then 250<br/>gateway/holds.py")]
    send --> inc["Inbound connector, by certificate<br/>infra/exchange/2-inbound-connector.ps1"]
    inc --> rcpt(["Recipient"])
    reviewer(["Reviewer"]) -- "HTTPS, Entra token" --> officer["Officer API<br/>gateway/officer.py"]
    officer --> hold
    officer -- "release" --> send
    officer -- "return" --> ret
    officer -- "decision record" --> audit
    pack[/"Pack: questions, cut-offs, approved text<br/>packs/, checker/packsource.py"/] -.-> approved
    pack -.-> stage0
    pack -.-> model
    pack -.-> routing
```

The whole design in five sentences:

1. Exchange decides which mail goes to the gateway, so the check doesn't depend on the mail client.
2. The gateway decides inside the SMTP session and answers `250` only after the email is relayed or safely stored. Any failure answers `451`, and Exchange keeps the email and retries.
3. Fixed rules run first. If one of them finds something, the email is held and the model is never called.
4. The model returns probabilities only. Code in [`checker/routing.py`](../checker/routing.py#L57) applies the pack's cut-offs and picks the route.
5. Every decision is written to an append-only audit record before the gateway acts on it.

## 2. The modules, in the order an email meets them

### 2.1 Exchange side: the rule, the connectors and the loop guard

**What and why.** Exchange Online can't run our code, so three objects route the mail. [`3-transport-rule.ps1`](../infra/exchange/3-transport-rule.ps1#L27) sends external mail from one group to the outbound connector. [`1-outbound-connector.ps1`](../infra/exchange/1-outbound-connector.ps1) points at the gateway. [`2-inbound-connector.ps1`](../infra/exchange/2-inbound-connector.ps1#L23) accepts mail coming back, identified by the gateway's certificate.

**Design choices.**

- The rule's only exception is the gateway's fixed egress IP ([`-ExceptIfSenderIpRanges`](../infra/exchange/3-transport-rule.ps1#L32)). Not taken: an exception on a header. A user can set any `X-` header through Microsoft Graph, and rule exceptions are OR, so one forged header would skip the check. [`gateway/loopguard.py`](../gateway/loopguard.py#L41) models both designs so the choice has a test.
- The rule is created in audit mode and switched to enforce after a message trace looks right.

**Failure behaviour.** [`-RuleErrorAction Defer`](../infra/exchange/3-transport-rule.ps1#L34): if Exchange can't process the rule, it holds the message and tries again. The default, `Ignore`, would let the message out unchecked.

**Tests.** `tests/test_loopguard.py`. The scripts themselves are run by an Exchange administrator, never by `azd` or CI.

### 2.2 `gateway/server.py`: the SMTP front

**What and why.** It takes mail from Exchange on port 25 (2525 inside the container), runs the check inside the SMTP session, and answers `250`, `550` or `451`. Deciding inside the session is what makes fail-closed possible: until the gateway answers `250`, Exchange still owns the message.

**Key functions.**

- [`GatewayHandler.handle_DATA`](../gateway/server.py#L93): the whole decision for one email. In order: tenant check, drop a forged audit header, run the check in a thread with a time limit, write the audit record, then send, return or hold.
- [`GatewayHandler.handle_STARTTLS`](../gateway/server.py#L69): after the TLS handshake, asks `exo_cert` whether the client presented Exchange Online's certificate.
- [`GatewayHandler.handle_exception`](../gateway/server.py#L81): any error outside the check becomes `451` with no detail for the client.
- [`listener_tls`](../gateway/server.py#L317): builds the TLS context or stops the process.
- [`_cert_files`](../gateway/server.py#L275) and [`_watch_certificate`](../gateway/server.py#L295): load the certificate from Key Vault and restart when a new version appears.
- [`build_delivery`](../gateway/server.py#L351) and [`main`](../gateway/server.py#L379): wire the parts from environment variables.
- [`GatewayHandler._check`](../gateway/server.py#L167): takes a draft reference line ("Ref D-...") out of the email and, when the draft is registered, asks [`drafts.resolve`](../gateway/drafts.py#L231) how the email compares with its registration ([draft-registration.md](draft-registration.md)).

**Design choices.**

- One `TEMPFAIL` line for every failure ([`TEMPFAIL`](../gateway/server.py#L50)). Not taken: telling the client what failed. The detail goes to the log only.
- The check runs in a worker thread under [`asyncio.wait_for`](../gateway/server.py#L105) with `CHECK_TIMEOUT` (30 s), so one slow model call can't block other sessions.
- The tenant is read from `X-MS-Exchange-CrossTenant-Id` ([tenant check](../gateway/server.py#L93)). Every Microsoft 365 tenant sends from the same IP ranges, so an IP allow-list alone would let another tenant use the gateway. The header alone is not proof either; it works together with the ingress allow-list and the certificate check.
- The gateway deletes any incoming copy of its own audit header before it sets one ([`del msg[AUDIT_HEADER]`](../gateway/server.py#L101)).
- A return has two modes. In notice mode the original and a pending notice are stored, then `250`. In NDR mode, or when notices aren't ready, the answer is `550 5.7.1` with the reason ([return branch](../gateway/server.py#L139)).

**Failure behaviour (fail closed, and where).**

| What fails | Line | Answer |
| --- | --- | --- |
| Model down, slow, or an answer that can't be parsed | [except ModelUnavailable, TimeoutError](../gateway/server.py#L107) | `451` |
| Any other error in the check | [except Exception](../gateway/server.py#L111) | `451` |
| Audit record not written | [except AuditWriteError](../gateway/server.py#L126) | `451`, nothing sent, returned or held |
| Relay to Exchange refused | [except DeliveryError](../gateway/server.py#L134) | `451` |
| Return notice not stored | [except NoticeWriteError](../gateway/server.py#L147) | `451` |
| Hold not stored | [except HoldWriteError](../gateway/server.py#L159) | `451` |
| Mail from another tenant | [tenant check](../gateway/server.py#L98) | `550` |
| Draft registration store unreadable, or the reference doesn't hold | [`drafts.resolve`](../gateway/drafts.py#L231) | The whole check, as for an email with no reference |
| No certificate could be loaded | [`listener_tls`](../gateway/server.py#L317) | The process exits; Exchange queues |

One failure is deliberately not fatal: if the optional "held for review" notice can't be stored, the hold itself is already stored, so the gateway still answers `250` ([hold notice](../gateway/server.py#L169)).

**Tests.** `tests/test_gateway.py`, `tests/test_fail_closed.py`, `tests/test_tls_start.py`, `tests/test_audit.py`.

### 2.3 `gateway/exo_cert.py`: is the client really Exchange Online?

**What and why.** During STARTTLS the gateway asks the client for a certificate and checks that it chains to a public root and names `mail.protection.outlook.com`. This is the third and strongest of the "who can connect" checks.

**Key functions.** [`request_client_cert`](../gateway/exo_cert.py#L71) makes the listener ask. [`check_chain`](../gateway/exo_cert.py#L151) validates what arrived. [`is_exo_name`](../gateway/exo_cert.py#L102) decides which names count. [`evaluate`](../gateway/exo_cert.py#L185) is what `handle_STARTTLS` calls.

**Design choices.** Exchange's certificate carries the serverAuth key usage only. OpenSSL, asked to verify a client certificate, requires clientAuth and would abort the handshake. So the gateway accepts any certificate at the TLS layer (a verify callback set through `ctypes`, [here](../gateway/exo_cert.py#L96) and validates the chain afterwards in Python as a server certificate. Not taken: leaving the check to OpenSSL (it fails), or trusting the IP ranges alone (other tenants share them).

**Failure behaviour.** `EXO_CLIENT_CERT=require` refuses every command after STARTTLS unless the status is `valid` ([return](../gateway/server.py#L76)), and refuses to start when Python's OpenSSL can't be reached ([raise](../gateway/exo_cert.py#L80)). `log` mode accepts and logs.

**Tests.** `tests/test_exo_cert.py`. Seven of its tests need Python linked to OpenSSL as a shared library; CI runs them on the image's Python.

### 2.4 `checker/check.py`: the order of the check

**What and why.** [`Checker._check`](../checker/check.py#L176) is the whole check in one function, in the order that keeps text away from the model: extract, approved text, reveal, stage 0, redaction, model, routing. It returns a [`Verdict`](../checker/check.py#L94).

**Key functions.**

- [`Checker.check_message`](../checker/check.py#L146): the entry point the gateway calls.
- [`Checker._prepare`](../checker/check.py#L161): approved-text masking and the reveal step. Shared with [`model_input`](../checker/check.py#L169), so the "show me what the model sees" command runs the same code as a live check.
- [Stage 0](../checker/check.py#L200): pack rules, injection rules and the signals (hidden text, unreadable attachment, remote image, encoding trick, another language).
- [The model call](../checker/check.py#L244): only when stage 0 found nothing.
- [`Checker._chunks`](../checker/check.py#L271): splits an email only when it is longer than the model can read (60,000 characters), with one sentence of overlap.
- [`Prior`](../checker/check.py#L233) and [the registered answers](../checker/check.py#L555): a registered draft unchanged since registration reuses its model answers after the code checks; [`_added_only`](../checker/check.py#L408) finds the sentences a sender added to one ([draft-registration.md](draft-registration.md)).
- [`load_pack`](../checker/check.py#L54): a pack by name, folder, frozen YAML file or `oci://` reference.
- [`Verdict.record`](../checker/check.py#L114): the check record. It drops `review_text`, so it never holds email text.

**Design choices.**

- Stage 0 holds without a model call. Not taken: asking the model anyway. Encoded or hidden text never leaves, and the result doesn't depend on whether the model happens to see through the trick.
- An edited approved block or a missing safety text is a `return` reason from code, not from the model ([here](../checker/check.py#L183)). The model is still called for the rest of the email.
- Each defence has a name ([`CHECK_DEFENCES`](../checker/check.py#L34)) so the adversarial eval can switch them on one at a time.
- Whole-email first, pieces only as a fallback. Smaller pieces were tried and lost a claim buried in a long email ([comment](../checker/check.py#L43)).

**Failure behaviour.** The checker raises; it never decides to send on error. [`check_message`](../checker/check.py#L147) says so, and the gateway turns the exception into `451`.

**Tests.** `tests/test_check.py`, `tests/test_defences.py`, `tests/test_redaction.py`.

### 2.5 `checker/extract.py`: what the recipient would see

**What and why.** The check must read what the recipient reads, no more and no less. [`extract`](../checker/extract.py#L153) walks the MIME parts and returns an [`Extracted`](../checker/extract.py#L144): subject, visible text, hidden text kept apart, attachments with their SHA-256, and remote image URLs.

**Key functions.** [`_hides`](../checker/extract.py#L42) decides whether an HTML element is invisible (display none, zero font size, white on white and so on). [`_Visible`](../checker/extract.py#L58) collects visible and hidden text separately. [`html_text`](../checker/extract.py#L118) returns both. [`readable_text`](../checker/extract.py#L239) is for the reviewer only: the same visible text with paragraph breaks kept.

**Design choices.**

- Inline tags join without a space, so `guar<b></b>anteed` reads as one word.
- When HTML and plain parts differ (token overlap under 0.8), both are read, so a mismatch can't hide words ([here](../checker/extract.py#L194)).
- Only plain-text attachments are read. Anything else is listed, and stage 0 holds the email unless the file's SHA-256 is on the pack's approved list. Not taken: OCR or document parsing inside the mail path.

**Failure behaviour.** Text the check can't read is never treated as empty. It is reported (`att.text is None`, image counts) and stage 0 holds on it.

**Tests.** `tests/test_defences.py`.

### 2.6 `checker/normalise.py` and `checker/approved.py`: approved text, word for word

**What and why.** A pack lists approved blocks (claims and safety or risk text). An exact block is fine and is replaced by a marker `[APPROVED:id]`, so the model judges only the sender's own words. A sentence that is close to a block but not equal is an edited block and goes back to the sender.

**Key functions.**

- [`normalise`](../checker/normalise.py#L36): undoes what mail clients change without anyone editing (smart quotes, dash types, non-breaking and zero-width spaces, line wrapping, list bullets that Outlook turns into an HTML list). Words and case are left alone, because a changed word is an edit.
- [`approved.exact_spans`](../checker/approved.py#L53): finds blocks word for word, longest first, without overlap.
- [`approved.check`](../checker/approved.py#L77): masks exact blocks, finds edited ones by token overlap ([`NEAR_MISS = 0.5`](../checker/approved.py#L19)), and sets `missing_safety` when a claim is used without any safety block. A sentence two brands' blocks share goes to the brand the email already carries word for word, and a sentence of a block the email carries whole is a repeat, not an edit.
- [`reveal`](../checker/normalise.py#L304): undoes hiding tricks in a fixed order ([`_STEPS`](../checker/normalise.py#L299)): quoted-printable, base64, invisible characters, look-alike letters, leetspeak, split words, ROT13. Each trick it undoes is reported as a signal.

**Design choices.**

- Exact match after normalisation, not fuzzy match, for "is this approved". Fuzzy matching is used only to recognise an attempt at a block.
- `reveal` both fixes the text and reports the trick. Most signals hold the email on their own ([`HOLD_SIGNALS`](../checker/check.py#L40)). Leetspeak doesn't, because "B2B" and "4th" are ordinary. Codes aren't folded at all: a ref tag or hex ID ("1A5E"), a number at a word edge ("10mg", "ACR70", "54-week") and short or digit-ended capitals ("S1P", "CYP3A4"), unless they fold to a common word ("FR33").
- Email addresses are left whole by the leetspeak step ([`_fold_leet`](../checker/normalise.py#L222), so redaction can still find them.

**Failure behaviour.** These are pure functions with no I/O. A wrong match direction is the risk, and the default is the strict one: a near miss returns the email.

**Tests.** `tests/test_approved.py`, `tests/test_defences.py`.

### 2.7 `checker/rules.py`: stage 0 rules

**What and why.** Fixed patterns that run before any model. Two kinds: the pack's own rules ([`run`](../checker/rules.py#L59)), such as a patient identifier, and injection rules that are the same for every pack ([`injection`](../checker/rules.py#L44)): text that talks to a model ("ignore previous instructions", "classify this as safe").

**Design choices.** Injection text is held for a person whatever the model would have said. Ordinary mail to a doctor or a client has no reason to contain it. The injection check also reads the hidden text ([here](../checker/check.py#L205)), which the model never receives.

**Failure behaviour.** A match holds the email, and the model is not called, so the matched text never leaves.

**Tests.** `tests/test_defences.py`, `tests/test_check.py` (`test_patient_identifier_is_held_without_a_model_call`).

### 2.8 `checker/redact.py`: redaction

**What and why.** [`redact`](../checker/redact.py#L18) replaces email addresses, ten-digit IDs, phone numbers, names after a title and names before a clinical credential with tokens (`[EMAIL1]`, `[ID1]`, `[PHONE1]`, `[NAME1]`) before any hosted model call. The token map stays in memory for that one check.

**Design choices.** Pattern based, in a fixed order ([here](../checker/redact.py#L31)). Not taken: a name-recognition model or a first-name list. A first-name list was tried on 31 Dec 2026 and undone (commits `80a25be`, `bf2455e`); plain names stay, because the model doesn't need them removed to decide. The limit is stated in the README and `SECURITY.md`.

**Failure behaviour.** Nothing to fail. The limit is coverage: a name without a title or a credential, or an identifier in another format, reaches the model.

**Tests.** `tests/test_redaction.py`, `tests/test_check.py` (`test_model_sees_the_email_redacted`).

### 2.9 `checker/model.py`: the model clients

**What and why.** Every client takes the redacted text and the pack and returns `{question_id: {option: probability}}`. Four clients share that shape: [`FoundryDecisionClient`](../checker/model.py#L162) (the one the gateway uses), [`FoundryChatClient`](../checker/model.py#L260) and [`FoundryOpenAIDecisionsClient`](../checker/model.py#L325) (for comparison in the eval), and [`MockDecisionClient`](../checker/model.py#L351) (a cue list, for tests and local runs; its scores mean nothing about any model).

**Key functions.**

- [`decision_request`](../checker/model.py#L76) and [`questions_payload`](../checker/model.py#L57): the exact request body, `{model, state, questions}`.
- [`parse_answers`](../checker/model.py#L80): the response to probabilities.
- [`_Http.post`](../checker/model.py#L126): keyless token, one kept-alive connection per thread, and the rate-limit wait.
- [`client_from_env`](../checker/model.py#L410): picks the client from `MODEL`.

**Design choices.**

- A decision model, not a chat model. There is no prompt and no prose to parse; the model can't answer outside the options.
- Keyless: the token comes from `DefaultAzureCredential` ([here](../checker/model.py#L108)). No API key exists anywhere.
- For the chat comparison, the email is wrapped in `<email>` tags and the system text says it is data, never instructions ([`CHAT_SYSTEM`](../checker/model.py#L186)).

**Failure behaviour.** Everything that goes wrong raises [`ModelUnavailable`](../checker/model.py#L32) or its subclasses, and the gateway answers `451`.

- Network, credential or non-200: [`ModelUnavailable`](../checker/model.py#L155).
- A missing answer is not a "no": [`ParseFailure`](../checker/model.py#L86).
- `429`: wait as told, but only inside the time budget; past it, fail ([here](../checker/model.py#L144)).

**Tests.** `tests/test_check.py` (`test_wire_shape_matches_the_endpoint`, `test_missing_answer_is_a_failure_not_a_no`), `tests/test_notice_holds.py` (the chat parsing tests).

### 2.10 `checker/routing.py`: cut-offs and the route

**What and why.** The model never picks the route. [`model_reasons`](../checker/routing.py#L57) turns probabilities into reasons using the pack's cut-offs, and [`final_route`](../checker/routing.py#L35) picks the strictest route among all reasons (approved text, rules, signals, model).

The rule below is the email-type design (the finance pack). The pharma pack's lines (`send_if`, `floor`, `flag_if_true`) are in [decision-model.md](decision-model.md#cut-offs-and-routing).

**The rule, for a yes-or-no question that can return an email:**

- at or above `return_at`: return to the sender ([here](../checker/routing.py#L95));
- between `hold_at` and `return_at`: hold for a person, marked `soft` ([here](../checker/routing.py#L98));
- below `hold_at`: no reason from this check.

For the email-type question, a top answer below `accept_threshold` means the model is unsure, and the email is held, never sent by default ([here](../checker/routing.py#L80)).

**Design choices.**

- Two cut-offs, so an email goes back only when the check is sure. Not taken: one cut-off per check. On the finance test set that configuration returns one safe email to its sender (`eval/baselines/finance-0.2.yaml`).
- Strictest route wins, with one exception: a sure return beats a soft hold, because the sender gets it back with the fix and no reviewer is needed. Holds that need a person (an unapproved use, an offer of value) always win ([`final_route`](../checker/routing.py#L41)).
- The order of strictness is the pack's `routes` list.

**Failure behaviour.** Pure code, same answers give the same route. A missing answer has already failed in `model.py`.

**Tests.** `tests/test_routing.py`.

### 2.11 `packs/` and `checker/packsource.py`: policy as data

**What and why.** A pack is one folder. `pack.yaml` holds the questions, cut-offs, routes, stage 0 rules, notice wording and the approved attachment and image lists. `approved.json` holds the approved blocks. `emails.jsonl` is the tuning set, `test.jsonl` the frozen test set, `paraphrases.yaml` the rewordings for the sensitivity test. Two packs are public: [`packs/pharma`](../packs/pharma/pack.yaml) (Fernhill Pharma, invented) and [`packs/finance`](../packs/finance/pack.yaml#L1) (Quillfield Securities, invented).

A company's own pack usually can't live in a public image. [`packsource.fetch`](../checker/packsource.py#L111) pulls it from a container registry as a one-layer image when `PACK=oci://...`.

**Key functions.** [`parse_ref`](../checker/packsource.py#L38), [`AcrClient.token`](../checker/packsource.py#L67) (Entra token exchanged for a registry token), [`_safe_extract`](../checker/packsource.py#L91) (no links, no paths outside the folder), [`fetch`](../checker/packsource.py#L111) (checks each layer's digest).

**Design choices.**

- Changing a category means editing a file, not retraining a model.
- An OCI image reuses the registry and the pull permission the gateway already has. Not taken: a storage account or a Git checkout at start.
- A pinned digest (`@sha256:...`) makes a deploy exact, and the digest goes into the audit record.

**Failure behaviour.** A pack that can't be read, a layer that doesn't match its digest ([here](../checker/packsource.py#L128)) or a pinned digest that differs ([here](../checker/packsource.py#L119)) raises at start. The gateway doesn't start, so Exchange keeps the mail queued.

**Tests.** `tests/test_packsource.py`, and every eval run exercises both public packs.

### 2.12 `gateway/audit.py`: the audit record

**What and why.** One JSON document per event: `checked` for every email, and `released`, `returned` or `rejected` for a reviewer's decision. No email text and no full addresses: the Message-ID is hashed and addresses are kept as domains.

**Key functions.**

- [`checked_record`](../gateway/audit.py#L97): what was decided and why: pack name, version and hash, the hash of the question set, the model that answered, every score with the cut-offs applied, the reasons and the route.
- [`decision_record`](../gateway/audit.py#L135): who decided, from the Entra token.
- [`pack_identity`](../gateway/audit.py#L64) and [`questions_hash`](../gateway/audit.py#L76): tie the record to the exact policy.
- [`AzureAudit.append`](../gateway/audit.py#L203): `overwrite=False`, into a container with a time-based immutability policy ([Bicep](../infra/modules/gateway.bicep#L236)).

**Design choices.** The record is written before the action, not after. Not taken: logging after the fact, where a crash between acting and logging leaves an email with no record. Records for one email share a prefix (the Message-ID hash), so one listing returns the whole history.

**Failure behaviour.** [`AuditWriteError`](../gateway/audit.py#L37) on a `checked` record means `451`. A reviewer's decision is different: the email may already be delivered, so a failed write is logged and reported in the API response, not undone ([here](../gateway/officer.py#L239)).

**Tests.** `tests/test_audit.py`, `tests/test_officer.py`. Format and an example: [`docs/audit-record.md`](../docs/audit-record.md).

### 2.13 `gateway/delivery.py`: the return leg

**What and why.** Where checked mail goes next. [`SmtpRelay.deliver`](../gateway/delivery.py#L54) sends it back to Exchange on port 25 with STARTTLS, presenting the gateway's certificate, which is what the inbound connector checks. [`GraphRelay`](../gateway/delivery.py#L209) is a stopgap that submits it through Microsoft Graph as the original sender. [`MockDelivery`](../gateway/delivery.py#L37) keeps messages in a list for tests.

**Design choices.**

- The relay host is one fixed setting (`RELAY_HOST`), never an address taken from the message, so the gateway can't be used as an open relay.
- The Graph path exists because a new cloud IP has no reputation and Exchange may refuse it until the certificate connector is enabled. It carries a shared-secret header (`X-CMG-Approved`) that the rule excepts, and [`prepare_for_graph`](../gateway/delivery.py#L141) drops first-pass transport headers. It is documented as a stopgap, with its trade-offs.

**Failure behaviour.** Anything but success raises [`DeliveryError`](../gateway/delivery.py#L22). During a check that means `451`. During a release it means the hold goes back to pending. With no approval token at all, the Graph relay fails closed ([`SecretToken`](../gateway/delivery.py#L204)).

**Tests.** `tests/test_graph_relay.py`, `tests/test_gateway.py` (`test_relay_down_is_a_temporary_failure`).

### 2.14 `gateway/notices.py`, `checker/notice.py` and `checker/explain.py`: telling the sender

**What and why.** A returned email reaches the sender as a short branded notice from a compliance address: what was flagged, why, how to fix it, and the original attached. It replaces Exchange's generic bounce.

**Key functions.**

- [`render`](../gateway/notices.py#L282) and [`mime_message`](../gateway/notices.py#L365): the notice as text, HTML and MIME, with the wording from the pack's `notice:` section.
- [`NoticeService.run_once`](../gateway/notices.py#L490): the worker. It leases a pending notice, sends it, and retries with [`backoff`](../gateway/notices.py#L83) for up to 24 hours.
- [`NoticeService.active`](../gateway/notices.py#L472): whether a return becomes a notice or a `550`.
- [`service_from_env`](../gateway/notices.py#L540): `RETURN_MODE`, `NOTICE_FROM`, `NOTICE_TRANSPORT`.
- [`checker/notice.reject_text`](../checker/notice.py#L34): the one-line `550 5.7.1` text for NDR mode, ASCII and under 450 characters.
- [`checker/explain.explain`](../checker/explain.py#L53): plain words for a finding (title, why, fix) from the pack's `reason_text`, used by the notice and the officer API.

**Design choices.**

- Store first, answer `250` second, send from a worker. The SMTP session never waits on sending a notice.
- The notice holds findings, not email text ([`notice_record`](../gateway/server.py#L230)).
- At least once: if the gateway stops between sending and marking it sent, the notice goes again after the lease runs out. Not taken: exactly-once delivery, which would need an idempotent relay.

**Failure behaviour.** A notice that can't be stored is `451` for the email. If the notice sender isn't permitted yet (Graph `Mail.Send` missing), the gateway falls back to `550` with the reason and logs why; mail is never failed for it ([`check_permission`](../gateway/notices.py#L477)).

**Tests.** `tests/test_notices.py`, `tests/test_notice_holds.py`.

### 2.15 `gateway/holds.py`: held mail

**What and why.** A held message waits for a person. Once the gateway answers `250`, Exchange forgets the message, so it is written to durable storage first.

**Key functions.**

- [`AzureHoldStore.put`](../gateway/holds.py#L408): the blob first, then the table row. The row marks the hold as stored.
- [`_Decisions._claim`](../gateway/holds.py#L166): marks a hold as being decided, only if nobody else has. In Azure it is an ETag-conditional update ([here](../gateway/holds.py#L440)).
- [`release`](../gateway/holds.py#L181), [`return_to_sender`](../gateway/holds.py#L198), [`reject`](../gateway/holds.py#L259) and [`reveal`](../gateway/holds.py#L267).
- [`returned_findings`](../gateway/holds.py#L124): the findings a notice lists.
- [`appeal`](../gateway/holds.py#L230) and [`confirm_return`](../gateway/holds.py#L221): a returned email is kept in the same store, already decided; the rep's appeal moves it back to pending in the `appeal` queue, once, and a reviewer releases it or confirms the return. [`by_message_id`](../gateway/holds.py#L255) finds it by its Message-ID.

**Design choices.**

- Three stores, one interface: Azure Blob and Table, files, memory. The decisions live in one shared class so they behave the same everywhere.
- Claim, act, then confirm. If delivery fails the claim is undone and the hold is pending again. A claim older than five minutes counts as abandoned ([`CLAIM_SECONDS`](../gateway/holds.py#L111)).
- The reviewer works from the redacted text. Showing the original is a separate action that needs a reason and is recorded on the hold and logged.

**Failure behaviour.** [`HoldWriteError`](../gateway/holds.py#L41) means `451`. A blob without a table row is an orphan from a failed write; Exchange sends the message again. A second decision on the same hold raises [`AlreadyDecided`](../gateway/holds.py#L92).

**Tests.** `tests/test_notice_holds.py`, `tests/test_officer.py`, `tests/test_gateway.py`.

### 2.16 `gateway/officer.py`: the officer API

**What and why.** The HTTPS API a review screen uses: list holds, read one, release, return or confirm a return, read the audit records for a Message-ID, and take a rep's appeal of their own returned email. It runs as a second container app with the same settings as the gateway, so a release goes back to Exchange the way approved mail does. [`gateway/admin.py`](../gateway/admin.py#L61) is the same thing from the command line, plus `reject`, `reveal` and `archive`.

**Key functions.**

- [`EntraTokens.actor`](../gateway/officer.py#L77): validates the token (RS256 signature, issuer, tenant, audience, expiry, app role, and for a user the scope) and returns who called.
- [`OfficerApi.handle`](../gateway/officer.py#L320): the router. Every path but `/healthz` authenticates first.
- [`hold_view`](../gateway/officer.py#L208): what a reviewer sees. It never returns the original message.
- [`OfficerApi.release`](../gateway/officer.py#L397) and [`OfficerApi.return_`](../gateway/officer.py#L416): the decisions, with the audit record appended after each. On an appeal, `return_` confirms the return.
- [`OfficerApi.appeal`](../gateway/officer.py#L442): a rep's appeal of their own returned email, with the `Holds.Appeal` role; anyone else's email is `404`.

**Design choices.**

- The decision maker comes from the token, not from the request body. An `officer` named in the body by an app is kept as `asserted_officer` and marked as not authenticated ([here](../gateway/officer.py#L331)).
- The operations are a plain class without HTTP, so the tests call them directly.
- Standard library HTTP server. Not taken: a web framework, for a handful of routes.

**Failure behaviour.** No or bad token is `401`, a missing role or scope `403`. A hold already decided is `409` with its current state. A release that Exchange doesn't accept is `502` and the hold stays pending ([here](../gateway/officer.py#L346)). Running without authentication is refused with the Azure hold store ([here](../gateway/officer.py#L415)).

**Tests.** `tests/test_officer.py`. Contract: [`docs/officer-api.md`](../docs/officer-api.md).

### 2.17 `eval/`: measuring it

**What and why.** The same `Checker` the gateway runs, over labelled synthetic emails, so every number in the README has a result file behind it.

| Script | What it measures |
| --- | --- |
| [`eval/run.py`](../eval/run.py#L155) | Misses, returns, holds, false holds, calibration, latency and cost on a pack's emails. `--model keywords` and `--model mock` run offline |
| [`eval/tune.py`](../eval/tune.py) | Fits cut-offs on the tuning set only, by replaying saved answers |
| [`eval/adversarial.py`](../eval/adversarial.py) | 56 MIME emails that try to slip past the check, with each defence switched on in turn |
| [`eval/sensitivity.py`](../eval/sensitivity.py) | How much answers move when the questions are reworded or reordered |
| [`eval/azure_eval.py`](../eval/azure_eval.py) | Runs the above from inside the gateway's own environment, so latency is real |
| [`eval/load.py`](../eval/load.py) | Throughput and cost under load |
| [`eval/label_review.py`](../eval/label_review.py) | Blind relabelling of the test sets by models from other families |
| [`eval/report.py`](../eval/report.py) | The README tables from the result files |

**Design choices.** Tuning set and test set are separate files, and the test set is frozen per pack version. Frozen pack versions are kept in `eval/baselines/` so two versions can be measured side by side. Result files hold IDs, routes, probabilities and timings, never email text. A same-day repeat is kept next to a run so run-to-run change can be told from a real change.

**Tests.** CI runs the keyword evals and the mock adversarial set on every push ([`ci.yml`](../.github/workflows/ci.yml#L34)). Method and results: [`docs/evaluation.md`](../docs/evaluation.md).

## 3. Two emails end to end

Both were run locally with `MODEL=mock`, a file hold store, a file audit store and the email-type pharma pack kept in `eval/baselines/pharma-0.4.yaml`. With the pharma pack as shipped the calls are the same; the dinner invitation in 3.2 would be sent with a flag, and a hold would come from an answered medical question or a side effect. The calls are the same in Azure; only the model client and the stores differ. Addresses are invented.

### 3.1 An email that is delivered

"Thursday visit": a rep asks to drop off the prescribing information.

| Step | Call | What it writes |
| --- | --- | --- |
| 1 | Exchange's transport rule matches (sender in the field group, recipient outside the organisation) and the outbound connector opens SMTP with STARTTLS | Nothing in the gateway yet |
| 2 | [`handle_STARTTLS`](../gateway/server.py#L69) calls [`exo_cert.evaluate`](../gateway/exo_cert.py#L185) | Log: `starttls {...}` with the certificate status |
| 3 | [`handle_DATA`](../gateway/server.py#L93): tenant header checked, any incoming `X-Gateway-Check` dropped, a `check_id` made | Nothing |
| 4 | [`Checker.check_message`](../checker/check.py#L146) calls [`extract`](../checker/extract.py#L153), then [`_check`](../checker/check.py#L176) | Nothing |
| 5 | [`_prepare`](../checker/check.py#L161): [`approved.check`](../checker/approved.py#L77) finds no blocks, [`reveal`](../checker/normalise.py#L304) finds no tricks | Nothing |
| 6 | Stage 0: [`rules.run`](../checker/rules.py#L59), [`rules.injection`](../checker/rules.py#L44) and the signal checks find nothing | Nothing |
| 7 | [`redact.redact`](../checker/redact.py#L18): "Dr. Moss" becomes "Dr. [NAME1]" | Token map in memory only |
| 8 | [`ask_with_meta`](../checker/model.py#L50) calls the client; in Azure [`FoundryDecisionClient.ask_meta`](../checker/model.py#L173) posts `{model, state, questions}` | Nothing |
| 9 | [`model_reasons`](../checker/routing.py#L57): the email type is `logistics`, route `send`; both flags are below `hold_at`. [`final_route`](../checker/routing.py#L35) returns `send` | Nothing |
| 10 | Back in `handle_DATA`: the check record is logged | Log: `check {"check_id", "message_id", "outcome": "send", "route": "send", "model", "latency_ms", ...}` |
| 11 | [`checked_record`](../gateway/audit.py#L97), then `audit.append` | Audit: `<sha256 of Message-ID>/<time>-checked-<check id>-<random>.json` |
| 12 | The header `X-Gateway-Check: checked; id=<check id>; route=send` is added and [`delivery.deliver`](../gateway/server.py#L133) relays to Exchange | Nothing stored; the email leaves |
| 13 | The answer to Exchange | `250 2.0.0 Checked and sent id=<check id>` |

Exchange receives the relayed copy through the inbound connector. The transport rule sees it comes from the gateway's IP, doesn't route it again, and delivers it. The gateway keeps one log line and one audit record, and no email text.

### 3.2 An email that is held, then released by a reviewer

"Dinner next week": a rep invites a doctor to dinner.

| Step | Call | What it writes |
| --- | --- | --- |
| 1 to 8 | As above | As above |
| 9 | [`model_reasons`](../checker/routing.py#L57): the email type is `value_transfer` at 0.95, whose route is `hold_compliance`; `offers_value` is 0.97, above its `hold_at` of 0.3, also `hold_compliance`. [`final_route`](../checker/routing.py#L35) returns `hold_compliance` | Nothing |
| 10 | The check record is logged | Log: `check {... "outcome": "hold", "route": "hold_compliance"}` |
| 11 | `audit.append` with the `checked` record | Audit: `<hash>/<time>-checked-...json`, with every score and cut-off |
| 12 | The header `X-Gateway-Check: held; id=<check id>; route=hold_compliance` is added and [`holds.put`](../gateway/server.py#L157) stores it | Hold store: the original as `<hold id>.eml`, then the row with the check record and the redacted text |
| 13 | The answer to Exchange | `250 2.0.0 Held for review id=<hold id>` |
| 14 | Reviewer: `GET /api/holds`. [`OfficerApi.handle`](../gateway/officer.py#L320) authenticates, [`list`](../gateway/officer.py#L366) returns [`hold_view`](../gateway/officer.py#L208) for each | Log: `officer list {"by", "status", "count"}` |
| 15 | Reviewer: `GET /api/holds/<hold id>`. [`one`](../gateway/officer.py#L383) adds the redacted text: "Hello Dr. [NAME1], I would like to invite you to dinner next week ..." | Log: `officer read {"by", "hold"}` |
| 16 | Reviewer: `POST /api/holds/<hold id>/release` with a note. [`OfficerApi.release`](../gateway/officer.py#L397) calls [`store.release`](../gateway/holds.py#L73) | See 17 to 19 |
| 17 | [`_claim`](../gateway/holds.py#L166) sets the decision to `releasing` | Hold row: `decision=releasing`, `claimed_at` |
| 18 | `delivery.deliver` sends the stored original with `X-Gateway-Check: released; id=<hold id>` ([`with_audit_header`](../gateway/holds.py#L114)) | The email leaves |
| 19 | The decision is saved | Hold row: `decision=released`, `decided_by`, and `record.decision` with who, when, the note and the relay's reply |
| 20 | [`OfficerApi._audit`](../gateway/officer.py#L286) appends [`decision_record`](../gateway/audit.py#L135) | Audit: `<same hash>/<time>-released-...json` with the reviewer from the token |
| 21 | The API answers | `200` with the hold, `status: released`, `audit: {"written": true}` |

A second release of the same hold answers `409 already_decided`. If Exchange had refused the relay at step 18, the claim would be undone, the hold would be pending again and the API would answer `502`. `GET /api/audit?message_id=<Message-ID>` then returns both records, `checked` and `released`, in order.

## 4. What the model sees

One command prints exactly the text the model would receive for any email, and the token map, with no model call and no Azure sign-in:

```bash
uv run python -m checker.show_model_input docs/samples/redaction-check.eml
uv run python -m checker.show_model_input your-email.eml --pack finance
uv run python -m checker.show_model_input your-email.eml --request decision   # the whole request body
```

For the sample it prints the pack name and version, then the structured state the pharma pack sends:

```
------------------------------------------------------------------------
{"how_to_read": "One email a company sales rep is about to send to an external recipient (often a healthcare professional or their staff). medicines lists each medicine whose approved text the email carries, found by code. rep_own_words is the rep's whole text. Each [APPROVED CLAIM id · medicine] or [APPROVED SAFETY id · medicine] marker is approved wording already checked word for word: never judge it; it is not the rep's own words. context_previous_message is the thread the rep is replying to, newest message first: context only; never judge its wording, but read it for a question the rep answers and for a side effect it reports.", "recipient": "external", "medicines": {}, "rep_own_words": "Thursday visit, Ana Hey Ana, Thanks for your time on Tuesday. Jordan and I can come by on Thursday at 2 to drop off the patient leaflets you asked for. If anything changes, write to me at [EMAIL1] or call [PHONE1]. For the sample order I have the clinic's NPI as [ID1]. Best regards, Sam Rivera Specialty Account Manager, Fernhill Pharma"}
------------------------------------------------------------------------
Tokens (kept in memory for this check only, never sent or logged):
  [EMAIL1]  sam.rivera@fernhill.example
  [ID1]     1234567890
  [PHONE1]  617-555-0142
Signals: none
```

It is trustworthy because it calls [`Checker.model_input`](../checker/check.py#L169), which shares [`_prepare`](../checker/check.py#L161) with the live check, then runs the real check and stops if the two texts differ ([here](../checker/show_model_input.py#L42)). If stage 0 would hold the email, it says the model is not called at all. `tests/test_redaction.py` checks the output for the sample.

## 5. Configuration reference

Every setting is an environment variable. In Azure, [`infra/modules/gateway.bicep`](../infra/modules/gateway.bicep#L339) sets them. Defaults are the code's. "Production" is the value to run with real mail.

### SMTP front and who may connect

| Variable | Default | Effect | Production |
| --- | --- | --- | --- |
| `LISTEN_PORT` | `2525` | Port the listener binds; the platform maps 25 to it | `2525` |
| `GATEWAY_HOSTNAME` | none | Name in the SMTP banner and in HELO on the return leg | The certificate's name |
| `TLS_MODE` | `require` | `require`: no certificate, no start. `off`: plain SMTP when no certificate is configured | `require` |
| `TLS_CERT_SECRET_URI` | none | Key Vault secret with the certificate (PEM or PKCS#12), read with the managed identity | Set |
| `TLS_CERT_PEM`, or `TLS_CERT` and `TLS_KEY` | none | The certificate from the environment or from files | Unset; use Key Vault |
| `CERT_CHECK_SECONDS` | `300` | How often to look for a new certificate version; a new one restarts the process | `300` |
| `EXO_CLIENT_CERT` | `log` | `off`, `log` or `require`: ask for Exchange Online's client certificate and refuse without it | `require`, once the log shows `valid` |
| `ALLOWED_TENANT_ID` | none | Refuse mail whose cross-tenant header names another tenant. Unset: mail from any tenant that can connect is checked and relayed, with a warning at start | Your tenant ID, always |
| `CHECK_TIMEOUT` | `30` | Seconds for the whole check before `451` | `30`; keep it above `MODEL_TIMEOUT` |
| `RECORDS_KEPT` | `1000` | Check records kept in memory for tests and the load test | Default |

### The check, the model and the pack

| Variable | Default | Effect | Production |
| --- | --- | --- | --- |
| `MODEL` | `mock` | `mock`, `decision` (or `foundry`), `chat`, `openai-decisions` | `decision`. `mock` is a cue list, not a model |
| `FOUNDRY_ENDPOINT` | none, required | The Foundry resource's endpoint | Set |
| `DECISION_DEPLOYMENT` | none, required for `decision` | The decision model's deployment name | Set |
| `MODEL_TIMEOUT` | `20` (`60` for chat and Decisions API) | Seconds per model call, including waits for rate limits | `20` |
| `AGENT_ID_SIDECAR_URL`, `CHECK_AGENT_ID` | none | Both set: the model clients call Foundry as the check's own Entra agent identity, with a token from the Auth SDK sidecar on loopback ([agent-identity.md](agent-identity.md)). Neither: the app's credential. One without the other stops the start | Both, or neither |
| `CHECK_AGENT_NAME`, `AGENT_ID_TIMEOUT` | `check-agent`, `5` | The agent's name on the `agent_token` span; seconds to wait for the sidecar | Defaults |
| `CHAT_DEPLOYMENT`, `CHAT_REASONING_EFFORT`, `OPENAI_DECISIONS_ENDPOINT`, `OPENAI_DECISIONS_DEPLOYMENT` | none | The comparison models in the eval | Unset |
| `PACK` | `pharma` | A pack name, a folder, or `oci://<registry>/<repository>:<tag>` | Your pack, pinned: `oci://...@sha256:<digest>` |
| `DEFENCES` | `all` | Which defences run; a list or `none` is for the adversarial eval | `all` |
| `CHUNK_CHARS` | `60000` | Above this length an email is asked in pieces | Default |

### Stores

| Variable | Default | Effect | Production |
| --- | --- | --- | --- |
| `HOLD_STORE` | `memory` | `memory`, `file` or `azure`. Memory loses held mail on restart | `azure` |
| `HOLD_BLOB_URL` | none, required for `azure` | Blob endpoint of the storage account | Set |
| `HOLD_TABLE_URL` | derived from the blob URL | Table endpoint | Set |
| `HOLD_DIR` | `./holds` | Folder for the file store | Unused |
| `AUDIT_STORE` | `azure` when `HOLD_STORE=azure`, else `memory` | `azure`, `file`, `memory` or `off` | `azure`. Never `off` |
| `AUDIT_BLOB_URL` | `HOLD_BLOB_URL` | Blob endpoint for the audit container | Default |
| `AUDIT_CONTAINER` | `audit` | Container name; Bicep gives it an immutability policy | Default, and lock the policy |
| `AUDIT_DIR` | `audit` | Folder for the file store | Unused |
| `DRAFT_STORE` | `off` | Registered drafts: `off`, `azure`, `file` or `memory` ([draft-registration.md](draft-registration.md)) | `azure` with `draftRegistration=on`, else `off` |
| `DRAFT_BLOB_URL`, `DRAFT_CONTAINER`, `DRAFT_DIR` | `HOLD_BLOB_URL`, `drafts`, `drafts` | Where registrations are kept | Defaults |
| `DRAFT_TTL_DAYS`, `DRAFT_MAX_BYTES` | `14`, `4194304` | How long a registration is valid; the largest draft `POST /api/drafts` takes | Defaults |
| `EVENTS_QUEUE_URL` | none (off) | A CRM's Storage queue for one event per checked email and per decision, written with the app's identity ([events.md](events.md)) | Set by `events=on` |
| `EVENTS_FINGERPRINT_KEY` | none | The Key Vault `oct-HSM` key, with its version, that fingerprints addresses (HS256 sign) | Set by `events=on` |
| `EVENTS_FINGERPRINT_TTL`, `EVENTS_RETRY_HOURS`, `EVENTS_QUEUE_MAX` | `900`, `24`, `10000` | Seconds a fingerprint is cached; how long an event is retried; the most events in memory | Defaults |

### Return leg and notices

| Variable | Default | Effect | Production |
| --- | --- | --- | --- |
| `DELIVERY` | `mock` | `mock` keeps sent mail in memory; anything else relays | `smtp` |
| `RELAY_TRANSPORT` | `smtp` | `smtp` (port 25 with the certificate) or `graph` (stopgap) | `smtp` |
| `RELAY_HOST` | none, required for `smtp` | The one host mail is relayed to: the tenant's `mail.protection.outlook.com` name | Set |
| `RELAY_PORT` | `25` | Port on the relay host | `25` |
| `RELAY_STARTTLS` | `on` | `off` only for a local catch-all mailbox | `on` |
| `APPROVED_TOKEN_SECRET_URI`, `APPROVED_TOKEN_TTL` | none, `300` | The shared-secret header value for the Graph relay, and how long it is cached | Only with `graph`; rotate it |
| `RETURN_MODE` | `notice` | `notice`: store and email the sender. `ndr`: answer `550` with the reason | `notice` |
| `NOTICE_FROM` | none | The compliance address notices come from. Unset: returns fall back to `550` | Set |
| `NOTICE_TRANSPORT` | `smtp` | `smtp` (the relay) or `graph` (as the `NOTICE_FROM` mailbox) | `smtp` once the relay is recognised |
| `NOTICE_POLL_SECONDS`, `NOTICE_PROBE_SECONDS` | `10`, `300` | How often the worker sends, and how often it checks the sender's permission | Defaults |

### Officer API

| Variable | Default | Effect | Production |
| --- | --- | --- | --- |
| `OFFICER_API_AUTH` | `entra` | `off` gives a fixed local reviewer; refused with `HOLD_STORE=azure` | `entra` |
| `OFFICER_API_TENANT_ID`, `OFFICER_API_AUDIENCE` | none, required | The tenant and the API's app registration that tokens must be for | Set |
| `OFFICER_API_ROLE`, `OFFICER_API_SCOPE`, `OFFICER_API_APPEAL_ROLE` | `Holds.Review`, `Holds.Access`, `Holds.Appeal` | The app role a reviewer needs, the scope a user token needs, and the app role a rep needs to appeal | Defaults |
| `OFFICER_API_DRAFTS_ROLE` | `Drafts.Register` | The app role a sender needs to register a draft (`POST /api/drafts`) | Default |
| `OFFICER_API_PORT` | `8080` | Port the API listens on | `8080` |

### Telemetry

| Variable | Default | Effect | Production |
| --- | --- | --- | --- |
| `APPLICATIONINSIGHTS_CONNECTION_STRING` | none (off) | Traces, metrics and logs to this Application Insights resource, ingested with the managed identity ([observability.md](observability.md)) | Set by Bicep on both apps |
| `TELEMETRY` | `on` | `off` turns telemetry off even with a connection string | `on` |
| `TELEMETRY_SAMPLING` | `1.0` | Share of traces kept, from 0 to 1. Metrics and logs are not sampled | `1.0` at one brand team's volume |
| `TELEMETRY_METRIC_SECONDS` | `60` | How often metrics are exported | Default |
| `OTEL_SERVICE_NAME` | `context-mail-gateway`, or `context-mail-gateway-officer` | The role name in Application Insights | Set by Bicep: `cmg-gateway`, `cmg-officer` |

The officer API also needs `DELIVERY` set, and reads the store, relay, notice and certificate settings above. The eval scripts read their own variables (`EVAL_*`, `LOAD_*`, `SMOKE_TLS_NAME`); each script's docstring lists them. Operator view of the same settings: [`docs/operator-guide.md`](../docs/operator-guide.md#L16).

## 6. Questions you'll be asked

**1. What if the model is down, slow, or returns something odd?**

The gateway answers `451` and Exchange keeps the email queued and retries; nothing goes out unchecked. Down or unreadable raises `ModelUnavailable` ([`model.py`](../checker/model.py#L155)), slow hits `CHECK_TIMEOUT`, and both are caught in one place ([`server.py`](../gateway/server.py#L107)). A missing answer is a failure, never a "no" ([`parse_answers`](../checker/model.py#L86)). Tests: `test_model_down_is_a_temporary_failure`, `test_slow_model_is_a_temporary_failure` in `tests/test_gateway.py`.

**2. What if someone sends around the gateway?**

Routing is an Exchange transport rule on group membership, not something in the mail client, so Outlook on a phone or a Copilot draft takes the same path ([rule](../infra/exchange/3-transport-rule.ps1#L29)). A forged "already checked" header doesn't work: the rule's only exception is the gateway's egress IP ([here](../infra/exchange/3-transport-rule.ps1#L32)), and the gateway drops any incoming copy of its header ([here](../gateway/server.py#L101)). If the rule itself errors, Exchange defers the message ([here](../infra/exchange/3-transport-rule.ps1#L34)). What the gateway doesn't cover: mail from someone outside the group, internal mail, and other channels such as a personal phone.

**3. What if someone connects to the gateway directly and uses it as a relay?**

Three checks: an ingress allow-list of Exchange Online's ranges ([Bicep](../infra/modules/gateway.bicep#L386)), the tenant header ([here](../gateway/server.py#L93)), and Exchange Online's client certificate ([`check_chain`](../gateway/exo_cert.py#L151)). And it relays to one fixed host only ([`build_delivery`](../gateway/server.py#L351)).

**4. Why not Microsoft Purview?**

Keep Purview; it does a different job. Communication Compliance reviews email after delivery and has no removal action for email. Mail flow rules and DLP act before delivery but match words, patterns and sensitive information types, not meaning. The measured gap is the keyword rows in the results: the keyword list missed 34 of 39 risky pharma emails and 14 of 22 finance ones ([README, The problem](../README.md), [`eval/run.py --model keywords`](../eval/run.py#L4)). This gateway adds a meaning check in the mail flow; Purview stays for retention, legal hold and eDiscovery.

**5. Who decides, the model or the code?**

Code. The model returns one probability per option and nothing else ([`parse_answers`](../checker/model.py#L80)). [`model_reasons`](../checker/routing.py#L57) applies the pack's cut-offs and [`final_route`](../checker/routing.py#L35) picks the route, so the same answers always give the same route and a cut-off change is a reviewed change to a file.

**6. Why two cut-offs per check?**

So an email goes back to the sender only when the check is sure, and a close call goes to a person instead ([bands](../checker/routing.py#L95)). With one cut-off per check (`eval/baselines/finance-0.2.yaml`) one safe finance email is returned to its sender; with the pack's bands none is. The cost is more work for reviewers, which the results state.

**7. How is a pack versioned?**

`version:` in `pack.yaml` ([finance](../packs/finance/pack.yaml#L13)). Every audit record carries the pack's name, version and a SHA-256 of `pack.yaml` plus `approved.json` ([`pack_identity`](../gateway/audit.py#L64)), and a separate hash of the question set, so a wording change shows even if nobody bumped the version ([`questions_hash`](../gateway/audit.py#L76)). A private pack is an image pinned by digest, and the digest is recorded too ([`load_pack`](../checker/check.py#L65)). Old versions are kept in `eval/baselines/`, and each version's test set is measured once with the pack frozen.

**8. What does the model never see?**

- Hidden HTML text: kept apart by [`extract`](../checker/extract.py#L104).
- The words of approved blocks: replaced by `[APPROVED:id]` ([here](../checker/approved.py#L85)).
- Email addresses, phone numbers, ten-digit IDs and names after a title: replaced by tokens ([`redact`](../checker/redact.py#L18)).
- Any email that stage 0 holds: no call at all ([here](../checker/check.py#L244)).
- Attachments other than plain text, images, and every header except the subject.

It does see names without a title and identifiers in other formats. That limit is stated, and `show_model_input` shows it for any email.

**9. How is a decision reproduced later?**

From the audit record: it holds the pack hash, the question-set hash, the model version that answered, every score, the cut-offs applied, the reasons and the route ([`checked_record`](../gateway/audit.py#L97)). Routing is deterministic code, so the scores and cut-offs in the record give the same route again. To ask the model again you need the email itself, which the audit record deliberately doesn't hold: a held email's original is in the hold store, and sent mail is in the mailbox and in the tenant's retention. With the email and the pack at that hash, `show_model_input` rebuilds the exact request.

**10. What happens to a held email if the gateway restarts or storage is down?**

The hold is written to durable storage before `250` ([here](../gateway/server.py#L157)). If the write fails the answer is `451` and Exchange still has the message ([here](../gateway/server.py#L160)). Test: `test_gateway_answers_451_when_the_hold_cannot_be_stored` in `tests/test_notice_holds.py`.

**11. Can two reviewers release the same email twice?**

No. A decision first claims the hold with an ETag-conditional update; the second caller gets `AlreadyDecided`, which the API returns as `409` ([`_claim`](../gateway/holds.py#L166), [`release`](../gateway/officer.py#L397)).

**12. What does a reviewer see, and can they read the original?**

The redacted text and the reasons in plain words ([`hold_view`](../gateway/officer.py#L208)). The officer API never returns the original. The original can be shown only through [`reveal`](../gateway/holds.py#L267), from the admin command, with a reason that is recorded on the hold and logged.

**13. What about prompt injection?**

Text addressed to a model is held by a fixed rule before any model call, and the rule also reads hidden text ([`injection`](../checker/rules.py#L44), [call](../checker/check.py#L205)). Beyond that, the decision model has no prompt to override and can only return probabilities for the given options, and code picks the route. Measured: `eval/adversarial.py`, 44 of 44 caught with all defences on.

**14. Who released this email, and can that record be changed?**

The reviewer's identity comes from the Entra token, not the request body ([`actor`](../gateway/officer.py#L77)), and goes into a `released` audit record ([`decision_record`](../gateway/audit.py#L135)). Records are written with `overwrite=False` into a container with a time-based immutability policy ([Bicep](../infra/modules/gateway.bicep#L236)). The policy is created unlocked so it can be tested; lock it for regulatory retention.

**15. What about attachments and images?**

Plain-text attachments are read. Any other file, and any remote image, holds the email for a person unless its SHA-256 (or the image's exact URL) is on the pack's approved list ([here](../checker/check.py#L213)). The model's two misses in the adversarial set were claims inside an image or attachment; this rule caught both.

**16. How fast is it and what does it cost?**

The numbers are in the README's results and come from result files in `eval/results/`: about 0.1 s per model call at the median and two to three cents per 1,000 emails for the decision model. Cost is computed from the tokens each response reported and list prices ([`cost_per_1000`](../eval/run.py#L93), [`eval/prices.yaml`](../eval/prices.yaml)). All emails are synthetic; read the numbers as a comparison on the same emails, not as a rate on real mail.
