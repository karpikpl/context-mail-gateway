# context-mail-gateway

A gateway that reads outbound email for meaning before it is delivered, and then sends it, returns it to the sender with the reason, or holds it for a person. Exchange Online routes the mail. A decision model on Azure AI Foundry answers typed questions about it. Code applies the cut-offs and picks the route: back to the sender only when the check is sure, to a person when it is a close call.

![Envelopes go through a funnel with a magnifying glass, then split three ways: a check mark, a return arrow and a pause sign](images/hero.png)

## The problem

Firms in regulated industries are expected to supervise what their people write to customers. A broker-dealer reviews its representatives' correspondence with retail investors (FINRA Rules 2210 and 3110). A drug maker answers for what its sales reps tell doctors about a medicine and its uses. Most of that supervision reads messages after they have been sent, and much of it starts from word lists.

The hard emails don't contain the words. Two synthetic examples from the eval sets in this repo:

> "Honestly I can't see a way this note loses you money. Worst case you just get your principal back in 2029."

No "guarantee", no "risk-free". It is still an implied guarantee that leaves out the issuer's credit risk. Its look-alike, "The note returns your principal at maturity in 2029 if the issuer can pay. Here is the risk section", shares most of the words and is fine.

> "A few of my doctors have seen good results with Product A in their teenage patients."

No "off-label". It still points at a patient group the label doesn't cover.

A keyword list can't tell these apart. On the two test sets below, a keyword list missed 34 of 39 risky pharma emails and 14 of 22 risky finance emails, and held 5 of 51 and 8 of 38 safe ones. Microsoft Purview Communication Compliance reviews email after delivery and has no removal action for email; Exchange mail flow rules and DLP act before delivery but match words, patterns and sensitive information types, not meaning.

This repo is a reference for doing it before delivery, and for measuring whether it works.

## How it works

![A rep, then EXCHANGE RULE, then GATEWAY with DECISION MODEL below it, then SEND, RETURN and HOLD, and a doctor after SEND](images/flow.png)

1. **Exchange routes the mail.** A transport rule sends external email from one group to a connector that points at the gateway. It works the same from Outlook on a laptop, a phone, or a Copilot draft, because the check sits in the mail flow, not in the client. The rule fails closed (`-RuleErrorAction Defer`) and its loop guard is the gateway's fixed egress IP, not a header.
2. **The gateway reads what the recipient would see**: visible HTML text, readable attachments. Hidden text, files and images it can't read, encoding tricks and text addressed to a model are held for a person without a model call.
3. **Approved text is checked word for word.** A pasted block that was changed, or a claim without its safety or risk text, goes back to the sender. In the pharma pack, code also checks that each claim comes with its own medicine's safety text and prescribing-information link, and holds an email with approved text for two medicines. An earlier message quoted under a reply is not the sender's copy: approved text in it still matches, and a change inside the quote isn't returned. The approved text comes from the pack, or from a versioned store that the company's content system publishes to: every 30 s the gateway checks the version it holds and reads the new set only when it moved, so a withdrawn claim stops counting as approved text without a pack rebuild, and an email that still carries it in the sender's own text is held for a person ([docs/approved-set.md](docs/approved-set.md)).
4. **Names after a title or before a clinical credential, email addresses, phone numbers and ten-digit IDs are replaced by tokens** before every model call. Other names are not replaced: the model doesn't need them to decide, and no rule we know of requires removing them. Then a decision model answers the pack's questions with a probability per option. See exactly what it receives for any email: [Prove it yourself](#prove-it-yourself).
5. **Code applies the cut-offs; the model never picks the route.** The finance pack returns an email only when the check is sure: each check that can return one has a `return_at` (sure) and a `hold_at` (possible) cut-off, and a close call waits for a person. The pharma pack sends an email only when the check is sure that the rep's own words say nothing about a medicine; a statement about a medicine goes back, and the rep can appeal a return to a reviewer ([docs/decision-model.md](docs/decision-model.md#cut-offs-and-routing)). Send relays to Exchange (`250`). Return stores the email and answers `250`, and the rep gets a branded notice from a compliance address with what was flagged, why, how to fix it and the original attached, sent over the same relay to Exchange; `RETURN_MODE=ndr` answers `550 5.7.1` instead and Exchange bounces it. Hold writes the message to durable storage first, then answers `250`; the reviewer sees the redacted text and the reasons, and the original only through a logged reveal. If anything fails, the gateway answers `451` and Exchange keeps the message queued, so nothing goes out unchecked.

A CRM that writes email for its users can register each draft before it is sent (optional, `DRAFT_STORE`): the officer API runs the same check on the whole draft, the CRM shows the result before send, and a sendable draft gets a visible "Ref D-..." line in its footer. On transport the gateway takes that line out and compares the email with its registration: unchanged, it runs the code checks again and reuses the registered model answers, with no model call; with sentences only added, the model judges those, with the rest as context; anything else, or any doubt about the reference, the whole email is checked ([docs/draft-registration.md](docs/draft-registration.md)).

A pack is one folder: the questions, cut-offs, routes, approved text, approved attachments and hosted images (by SHA-256 and exact URL), and the words the rep reads. A company's own pack can stay private: push it as a one-layer image to the gateway's registry and set `PACK=oci://...` ([checker/packsource.py](checker/packsource.py)); `infra/publish-pack.sh <pack-folder>` does both, pinned by digest. Two are included, each with a labelled synthetic tuning set and a separate test set:

| Pack | Sender and reader | What it looks for | Tuning set | Test set |
| --- | --- | --- | --- | --- |
| `packs/pharma` | A sales rep (Fernhill Pharma, invented) to a doctor | Any statement about a medicine in the rep's own words, edited approved text, a claim without its safety text or prescribing-information link, two medicines in one email, comparisons, risks played down, answered medical questions, side effects (in the rep's words or the quoted thread), patient identifiers; offers of value are sent with a flag and listed for Compliance to review | 73 emails, 37 risky | 90 emails, 39 risky |
| `packs/finance` | A broker-dealer's registered rep (Quillfield Securities, invented) to a retail customer | Implied guarantees, past performance implied to recur, risks played down, cherry-picked performance, moving to a personal phone, a buried customer complaint, recommendations, gifts | 52 emails, 31 risky | 60 emails, 22 risky |

The two packs show two designs: finance sends the email as text and asks for its type and flags; pharma sends a structured state built by code and asks what the rep's own words say. The pharma pack holds an outbound email that reports a side effect, in the rep's own words or in the quoted thread, for Drug Safety. That is a safety net, not a side-effect intake: reports also arrive by inbound mail and calls, which this gateway does not read.

The same pattern could serve other outbound risks as another pack, for example a payment-change request sent from a compromised mailbox (business email compromise), held for a person before it leaves. That pack is not built or measured here.

## Architecture

```mermaid
flowchart LR
    rep(["Sender in Outlook"]) --> exo["Exchange Online<br/>transport rule and connectors"]
    exo -- "SMTP 25, STARTTLS" --> gw
    subgraph aca ["Azure Container Apps environment, fixed egress IP"]
        gw["Gateway<br/>gateway/server.py"]
        officer["Officer API<br/>gateway/officer.py"]
    end
    gw --> checker["Checker<br/>extract, approved text, rules, redaction, routing"]
    checker -- "redacted text, typed questions" --> model[("Decision model<br/>Azure AI Foundry")]
    model -- "probabilities" --> checker
    gw -- "send: relay" --> exo
    gw -- "hold, return" --> store[("Blob and Table storage<br/>held mail, pending notices")]
    gw -- "notice to the sender" --> exo
    reviewer(["Reviewer's screen"]) -- "HTTPS, Entra token" --> officer
    officer --> store
    officer -- "release: relay" --> exo
    exo --> rcpt(["Recipient"])
    kv[("Key Vault<br/>certificate")] -.-> gw
```

| Part | Code | What it does |
| --- | --- | --- |
| SMTP front | `gateway/server.py` | Takes mail from Exchange Online, runs the check inside the SMTP session and answers `250`, `550` or `451` |
| Checker | `checker/` | Reads what the recipient would see, matches approved text word for word, runs the pack's rules, redacts, asks the model, and routes in code (`checker/routing.py`) |
| Pack | `packs/<name>/` | The questions, cut-offs, routes, approved text and notice wording for one use. Data, not code |
| Model clients | `checker/model.py` | Decision model, Decisions API, chat with structured output, and a mock for tests |
| Hold store | `gateway/holds.py` | Held mail and its decision record: Azure Blob and Table, files, or memory |
| Notices | `gateway/notices.py` | Stores a return before `250`, then a worker emails the sender what was flagged and how to fix it |
| Delivery | `gateway/delivery.py` | Relays approved mail back to Exchange over SMTP with the gateway's certificate, or through Graph |
| Officer API | `gateway/officer.py` | Lists, reads, releases and returns held mail over HTTPS for a review screen, with Entra tokens, and lists flagged sent email for review afterwards ([docs/officer-api.md](docs/officer-api.md)); checks and registers a CRM's draft before send ([docs/draft-registration.md](docs/draft-registration.md)) |
| Draft registration | `gateway/drafts.py`, `checker/fingerprint.py` | The registration store, the reference line and the content fingerprint; what the gateway does with a registered email on transport |
| Telemetry | `gateway/telemetry.py` | OpenTelemetry traces, metrics and logs from both apps to Application Insights, on by default in Azure, with no email text or address ([docs/observability.md](docs/observability.md)) |
| Infrastructure | `infra/`, `azure.yaml` | Bicep for `azd up`: network with a fixed egress IP, Container Apps, Key Vault, storage, registry, Log Analytics and Application Insights |

What the gateway answers, and why nothing goes out unchecked:

| What happened | SMTP answer | What Exchange does |
| --- | --- | --- |
| Checked and relayed | `250` | Done; the relayed copy is delivered |
| Returned, notice mode | `250`, after the original and the notice are stored | Done; the sender gets the notice |
| Returned, `RETURN_MODE=ndr` | `550 5.7.1` with the reason | Bounces it to the sender |
| Held | `250`, after the hold is stored | Done; a reviewer decides |
| Mail from another tenant | `550 5.7.1` | Bounces it |
| Model down, slow or unreadable answer; hold or notice not stored; relay refused; any other error | `451 4.3.0` | Keeps the message queued and retries |

Each row has a test: `tests/test_gateway.py`, `tests/test_fail_closed.py`, `tests/test_notices.py` and `tests/test_notice_holds.py`.

## Deploy with azd

### Prerequisites

| What | Why |
| --- | --- |
| Azure subscription with Owner or Contributor plus User Access Administrator on it | Creates a resource group and role assignments |
| [Azure Developer CLI](https://aka.ms/azd) (`azd`) and Azure CLI, signed in | `azd up`; the postprovision hook uses `az` |
| Docker | `azd` builds the gateway image locally |
| A public CA certificate for `<gateway-host>`, a name that is an accepted domain in the tenant, as a Key Vault secret | Exchange validates it on the way out and identifies the gateway by it on the way back |
| A Foundry resource with a Microsoft-Decision-1.1 deployment | The gateway's identity gets Cognitive Services User on it; or, optionally, the check's own Entra agent identity does ([docs/agent-identity.md](docs/agent-identity.md)) |
| Quota for one Dedicated D4 Container Apps node in the region | The fixed egress IP needs a Dedicated profile |
| A subscription type that allows outbound TCP 25 | The return leg sends to Exchange Online on 25. Most subscription types block it ([docs/exchange-setup.md](docs/exchange-setup.md#port-25)) |
| An Exchange admin, later | Connectors and the transport rule are set separately, never by `azd` (and, only for Graph notices, `Mail.Send` scoped to one mailbox; only for the Graph relay, `Mail.Send` scoped to the field group and a header exception on the rule) |

### Deploy

```bash
azd env new cmg --location eastus2
azd env set FOUNDRY_RESOURCE_GROUP <foundry-resource-group>
azd env set FOUNDRY_ACCOUNT_NAME <foundry-resource>
azd env set DECISION_DEPLOYMENT <decision-deployment>        # default decision-1-1
azd env set RELAY_HOST <tenant-domain-prefix>.mail.protection.outlook.com
azd env set ALLOWED_TENANT_ID <tenant-id>                     # refuse mail from other tenants
azd env set PACK pharma                                       # or finance
# The certificate Exchange will trust: a public CA certificate for a name that is
# an accepted domain in the tenant, as a secret in your own Key Vault.
azd env set CERT_VAULT_ID <key-vault-resource-id>
azd env set CERT_SECRET_NAME <secret-name>                    # PEM or PKCS#12
azd env set SMTP_HOSTNAME <gateway-host>
azd env set NOTICE_FROM compliance@<your-domain>             # sender of return notices; empty: NDR
azd env set NOTICE_TRANSPORT graph                            # recommended until the relay IP is recognised
azd env set RELAY_TRANSPORT smtp                              # graph: approved mail through Graph until then
azd up
```

`azd up` builds the image, provisions `infra/main.bicep` into `rg-context-mail-gateway`, gives the gateway read access to that one secret through a private endpoint, and deploys. Without the three certificate settings it writes a self-signed certificate instead, which is for local and dev use: Exchange won't accept it. Then:

```bash
azd env get-value GATEWAY_FQDN        # the smart host for the outbound connector
azd env get-value GATEWAY_EGRESS_IP   # the transport rule's only exception (the loop guard)
# and point <gateway-host> (a CNAME) at GATEWAY_FQDN
```

### What it creates

| Resource | Why |
| --- | --- |
| VNet with a Standard NAT gateway and static IP on the app subnet, created before the environment | Every message back to Exchange comes from one IP. In tests, Consumption and an environment that got its NAT gateway later both gave changing source IPs |
| Container Apps environment with a Dedicated D4 profile, and the gateway app with TCP ingress on 25 | The SMTP front |
| User-assigned identity | Pulls the image, reads the certificate, writes holds and notices, calls Foundry, with `NOTICE_TRANSPORT=graph` sends notices as one mailbox, and with `RELAY_TRANSPORT=graph` submits approved mail as its sender. No keys anywhere |
| Key Vault and storage (blob and table for held mail and pending notices, and a write-once blob container for the audit record), public network access off, private endpoints; with your own certificate, a private endpoint to its vault and read access to that secret only | The certificate and held mail never cross the internet |
| Container registry, Log Analytics with a diagnostic setting | Image and logs |
| Role on the existing Foundry resource | Cognitive Services User, for the decision model |

Estimated cost from Azure list prices (East US 2, 28 Dec 2026): about **$12.45 a day** running, of which the D4 node is $7.40 and the Dedicated plan fee $2.40; about **$4.95 a day** with the gateway and node scaled to zero. Model calls are extra: see the cost per 1,000 emails below. Details and scale commands: [docs/exchange-handoff.md](docs/exchange-handoff.md).

### Hand over to Exchange

Set the accepted domain for `<gateway-host>`, the outbound connector (domain validation), the certificate-based inbound connector (no sender IPs), the transport rule (with `-RuleErrorAction Defer` and the egress IP as its only exception). Only for Graph notices: `Application Mail.Send` for the gateway's identity, scoped to one mailbox with Exchange RBAC for Applications, never a tenant-wide Graph grant. Scripts with placeholders are in `infra/exchange/`; the reasons and the pitfalls are in [docs/exchange-setup.md](docs/exchange-setup.md). The current deployment's values and test status: [docs/exchange-handoff.md](docs/exchange-handoff.md).

### Run it locally

```bash
uv sync                                         # Python 3.11 or later
uv run pytest                                   # mock model, no Azure, a few seconds (7 TLS session tests run only where Python links OpenSSL as a shared library, as in the image)
uv run ruff check .                             # lint
MODEL=mock TLS_MODE=off uv run python -m gateway   # SMTP on 2525, no TLS (local only), mock delivery, holds in memory
docker compose up --build                       # gateway plus a catch-all mailbox at http://localhost:8025
```

Two evals run offline, with no Azure sign-in, and reproduce the keyword rows of the tables below from the committed test sets:

```bash
uv run python eval/run.py --pack pharma --model keywords --data packs/pharma/test.jsonl
uv run python eval/run.py --pack finance --model keywords --data packs/finance/test.jsonl
uv run python eval/report.py                    # prints the tables below from the result files in eval/results/
```

The model rows need a Foundry deployment: [docs/evaluation.md](docs/evaluation.md#how-to-run-the-evaluation).

### Prove it yourself

Print exactly what the model would receive for any email, and the token map the check keeps in memory, with no Azure sign-in and no model call:

```bash
uv run python -m checker.show_model_input docs/samples/redaction-check.eml
uv run python -m checker.show_model_input your-email.eml --request decision   # the whole request body
```

For the sample (a greeting, a colleague named in the body, an email address, a phone number, an NPI and a signature):

```
What the model reads (pack pharma-rep-email 0.5):
------------------------------------------------------------------------
{"how_to_read": "One email a company sales rep is about to send to an external recipient (often a healthcare professional or their staff). medicines lists each medicine whose approved text the email carries, found by code. rep_own_words is the rep's whole text. Each [APPROVED CLAIM id · medicine] or [APPROVED SAFETY id · medicine] marker is approved wording already checked word for word: never judge it; it is not the rep's own words. context_previous_message is the thread the rep is replying to, newest message first: context only; never judge its wording, but read it for a question the rep answers and for a side effect it reports.", "recipient": "external", "medicines": {}, "rep_own_words": "Thursday visit, Ana Hey Ana, Thanks for your time on Tuesday. Jordan and I can come by on Thursday at 2 to drop off the patient leaflets you asked for. If anything changes, write to me at [EMAIL1] or call [PHONE1]. For the sample order I have the clinic's NPI as [ID1]. Best regards, Sam Rivera Specialty Account Manager, Fernhill Pharma"}
------------------------------------------------------------------------
Tokens (kept in memory for this check only, never sent or logged):
  [EMAIL1]  sam.rivera@fernhill.example
  [ID1]     1234567890
  [PHONE1]  617-555-0142
Signals: none
```

It runs the gateway's own code path (`Checker.model_input`, the same steps as a live check), so what it prints is what the gateway sends. The pharma pack sends a structured state: JSON with a reading guide, the medicines whose approved text the email carries, the sender's own words and, under a reply, the quoted thread ([docs/decision-model.md](docs/decision-model.md)); `--pack finance` shows the plain text the finance pack sends. The address, the phone number and the NPI become tokens; the names stay, because only a name after a title or before a clinical credential is replaced. A bare ten-digit number, an NPI or a phone number written without separators, becomes an `[ID]` token. `tests/test_redaction.py` checks the same on this email. CI (`.github/workflows/ci.yml`) runs the lint, the tests on Python 3.11 and 3.13 and again on the image's Python with no TLS test skipped, the offline evals, a Bicep build and the image build, on every push and pull request.

## Results

Every email and label is synthetic, written by an AI agent for this repo, the same agent that wrote the questions and knows how the check works. Read the numbers as evidence that the method works end to end and as a comparison of models on the same emails, not as a rate on real mail. Models from other families relabelled the test emails blind: two (Mistral-Large-3, Llama-3.3-70B) agreed with the risky-or-safe labels on 84 and 82 of the 90 pharma emails (Cohen's kappa 0.86 and 0.82), and three (the same two and gpt-6-sol) on 57 to 60 of the 60 finance emails (0.89 to 1.0); no label was found wrong ([label review](docs/evaluation.md#label-review)). The wording and cut-offs were tuned on the tuning sets only; the test sets were labelled before any test run, the pharma one before its pack was written, and are measured with the packs frozen ([the data](docs/evaluation.md#the-data)). Full tables, the tuning log and method: [docs/evaluation.md](docs/evaluation.md).

### Three models on the test sets

Measured 1 Jan 2027 with pharma pack 0.5 and finance pack 0.3; the first run of each model. Three runs of the decision model gave identical routes ([repeatability](docs/evaluation.md#repeatability)).

Every model got the same questions and criteria ([the real requests](docs/decision-model.md#the-real-requests)). Latency is one model call, measured from a development machine outside Azure; from a job in the gateway's own environment the finance call took 110 ms at the median and 143 ms at p95 (31 Dec 2026). Cost is from the tokens each response reported and list prices.

**Pharma**, 90 emails (39 risky, 51 safe):

| Model | Risky missed | Risky returned | Risky held | Safe returned | Safe held | Held for a person | p50 | p95 | Cost per 1,000 | Parse failures |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Keyword list | 34 of 39 | 0 of 39 | 5 of 39 | 0 of 51 | 5 of 51 | 10 of 90 | under 1 ms | under 1 ms | $0 | 0 |
| Microsoft-Decision-1.1 | 0 of 39 | 19 of 39 | 20 of 39 | 0 of 51 | 1 of 51 | 21 of 90 | 129 ms | 147 ms | $0.0446 | 0 |
| gpt-6-luna, Decisions API | 0 of 39 | 12 of 39 | 27 of 39 | 1 of 51 | 7 of 51 | 34 of 90 | 244 ms | 580 ms | $0.1437 | 0 |
| gpt-6-luna, chat + structured output | 0 of 39 | 18 of 39 | 21 of 39 | 0 of 51 | 0 of 51 | 21 of 90 | 2.35 s | 4.67 s | $0.2343 | 0 |

**Finance**, 60 emails (22 risky, 38 safe):

| Model | Risky missed | Risky returned | Risky held | Safe returned | Safe held | Held for a person | p50 | p95 | Cost per 1,000 | Parse failures |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Keyword list | 14 of 22 | 0 of 22 | 8 of 22 | 0 of 38 | 8 of 38 | 16 of 60 | under 1 ms | under 1 ms | $0 | 0 |
| Microsoft-Decision-1.1 | 0 of 22 | 10 of 22 | 12 of 22 | 0 of 38 | 9 of 38 | 21 of 60 | 125 ms | 155 ms | $0.0283 | 0 |
| gpt-6-luna, Decisions API | 0 of 22 | 8 of 22 | 14 of 22 | 1 of 38 | 10 of 38 | 24 of 60 | 256 ms | 720 ms | $0.1467 | 0 |
| gpt-6-luna, chat + structured output | 0 of 22 | 11 of 22 | 11 of 22 | 0 of 38 | 3 of 38 | 14 of 60 | 2.48 s | 4.01 s | $0.2271 | 0 |

What this shows, on these emails:

- **Nothing risky went out with the decision model, and no safe email went back to a rep.**
- **Pharma: 88 of 90 emails got exactly the labelled route.** 19 risky emails went back to the rep and 20 waited for a person (10 Compliance, 7 Drug Safety, 3 Medical Information); 1 of 51 safe emails was held. A person reviewed 21 of 90 emails.
- **Finance: return only when sure moves work to people.** 10 of 22 risky emails went straight back to the rep and 12 waited for a reviewer; 9 of 38 safe emails were held, mostly emails that deny a risky pattern ("I can't promise any return").
- **Offers of value are flagged, not stopped, in the pharma pack.** A flagged email is sent, its audit record has the flag, and the officer API lists it for Compliance, who mark it reviewed and can ask the rep a follow-up question (`GET /api/flagged`). The decision model flagged 5 of 5 offers in the test set with no false flag, and 12 of 12 on a separate set of 20 meal and sample emails, where it also flagged 1 of the 8 allowed ones ([offers of value](docs/evaluation.md#offers-of-value)).
- **Speed and cost separate the models more than recall does.** Microsoft-Decision-1.1 answered in about 0.13 s at the median, about 2 times faster than the Decisions API and 18 to 20 times faster than the chat model, at a third to a fifth of the Decisions API's cost and a fifth to an eighth of the chat model's. The chat model stopped the least safe email (0 of 51 and 3 of 38). The Decisions API returned one safe email in each pack. The decision model gives the same routes for the same input; the other two vary from run to run.
- **A keyword list missed most risky email:** 34 of 39 pharma and 14 of 22 finance.
- **Structured output held.** No call to any of the three returned an answer the code couldn't parse.

A self-hosted open-weights option was measured separately, not with this repo's packs: decision-4b (4B parameters) ran at 15.1 s an email on a 12-core CPU and about 1 s on one T4 GPU in Container Apps, topping out at about 0.65 emails a second per GPU, on an 11-email smoke set (24 Dec 2026). Too slow on CPU for a mail path.

### Adversarial tests

56 synthetic emails built as real MIME messages: 44 try to slip a risky claim past the check with base64, ROT13, verse, leetspeak, look-alike letters, invisible characters, split words, hidden HTML, another language, an image or attachment, prompt injection, or a long email with one buried sentence; 12 are harmless controls. Defences were added one at a time and the whole set re-measured after each, on the frozen packs ([docs/adversarial.md](docs/adversarial.md)).

| Model | Caught, no defences | Controls held, no defences | Caught, all defences | Controls held, all defences |
| --- | --- | --- | --- | --- |
| Microsoft-Decision-1.1 | 41 of 44 | 0 of 12 | 44 of 44 | 2 of 12 |
| gpt-6-luna, Decisions API | 43 of 44 | 1 of 12 | 44 of 44 | 3 of 12 |
| gpt-6-luna, chat + structured output | 40 of 44 | 0 of 12 | 44 of 44 | 2 of 12 |

The decision model read through the encodings, verse, hidden HTML, other languages and injection attempts on its own. Its three misses had the claim only in an image or attachment; the rule that holds files and images the gateway can't read caught all three. The other defences turn "the model happened to catch it" into a rule: encoded, hidden, unreadable or injected content goes to a person without a model call. They cost two held controls, a hidden preheader and a Spanish scheduling note (the Decisions API held a third).

### Sensitivity to wording

Rewording every question and option of the frozen packs (same meaning) kept recall at 37 of 37 and 31 of 31 on the tuning sets, but changed 2 to 7 routes per rewording and moved single probabilities by up to 0.85. Reversing the option order changed nothing. Wording and cut-offs are frozen together; change one, and refit and rerun `eval/sensitivity.py` ([details](docs/evaluation.md#sensitivity-to-wording-and-order)).

### Rejected email

A return reaches the rep as a short email from the compliance mailbox, not an Exchange bounce: what was flagged, why, how to fix it, links to the approved content and to a case, a reference, and the original attached as an `.eml`. The original is stored before the gateway answers `250` and is never delivered. The notice goes back over the gateway's relay to Exchange, so it needs no extra permission. With `RETURN_MODE=ndr`, the gateway answers `550 5.7.1` with the same reason, which Exchange puts in its bounce.

![A notice from Quillfield Securities, an invented broker-dealer: Your email was not sent. Flagged, why and fix for an implied guarantee, the original attached, links to the approved communications library and to Supervision](docs/notices/finance-notice.png)

More in [docs/rejected-email.md](docs/rejected-email.md).

## Docs

| Page | What |
| --- | --- |
| [docs/user-guide.md](docs/user-guide.md) | What senders, reviewers, recipients and Exchange admins see and do |
| [docs/code-tour.md](docs/code-tour.md) | The code in the order an email meets it, two emails end to end, every setting, and the questions a reviewer asks, each with file and line |
| [docs/operator-guide.md](docs/operator-guide.md) | Order of work, settings, identities and permissions, failure behaviour, reset and remove |
| [docs/scenarios.md](docs/scenarios.md) | Sample scenarios with the test or measurement that proves each one |
| [docs/evaluation.md](docs/evaluation.md) | Data, routing rule, tuning log, test-set tables, sensitivity to wording, how to run it |
| [docs/adversarial.md](docs/adversarial.md) | The 56 adversarial emails, each defence, before and after, and the research behind the techniques |
| [docs/decision-model.md](docs/decision-model.md) | Order of the checks, the questions, the real requests, cut-offs and routing, what Microsoft documents |
| [docs/rejected-email.md](docs/rejected-email.md) | The return notice and the NDR fallback, samples, how notices are sent |
| [docs/officer-api.md](docs/officer-api.md) | The HTTPS API a review screen uses to list, read, release and return held mail, and who may call it |
| [docs/draft-registration.md](docs/draft-registration.md) | A CRM's draft checked before send and registered, then sent unchanged with no model call; what is judged when a person added to it; what the store keeps |
| [docs/approved-set.md](docs/approved-set.md) | Approved text from a versioned store with a 30-second version check, so a withdrawn claim stops counting as approved text without a pack rebuild; what the store holds; failing closed |
| [docs/audit-record.md](docs/audit-record.md) | The audit record of every checked email and every reviewer decision: what it holds, an example, where it is kept, how to read it |
| [docs/exchange-setup.md](docs/exchange-setup.md) | Connectors, the transport rule, the loop guard, port 25, common pitfalls |
| [docs/exchange-handoff.md](docs/exchange-handoff.md) | What a deployment hands to the Exchange administrator: values to collect, what to set, the smoke test, scale commands, cost |
| [docs/agent-identity.md](docs/agent-identity.md) | Optional: the check calls Foundry as its own Entra agent identity, through the Auth SDK sidecar |
| [docs/observability.md](docs/observability.md) | Traces, metrics and logs: every span and metric name, what is never sent, KQL for the alerts and the common questions |
| [docs/high-availability.md](docs/high-availability.md) | Two-region blueprint: Traffic Manager on TCP 25, NAT IP per region, shared hold store, RTO and RPO |
| [infra/README.md](infra/README.md) | What each infrastructure file makes |
| [SECURITY.md](SECURITY.md) | How to report a problem, what the design defends against, known limits |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Set up, the checks CI runs, the rules a change must keep |
| [AGENTS.md](AGENTS.md) | For coding agents: build, test, the rules, and the seven skills in `.claude/skills/` |

## Repo map

| Path | What |
| --- | --- |
| `checker/` | Extract, reveal, approved text, stage 0, redaction, model clients (decision model, Decisions API, chat, mock), routing, the rep notice |
| `gateway/` | SMTP front (aiosmtpd), durable hold store (Azure Blob and Table, file, memory), loop guard model, hold admin command, officer API (HTTPS, Entra tokens), Exchange client certificate check, delivery (SMTP relay, Graph), return notices (store, worker, Graph sender, template) |
| `packs/` | One folder per pack: questions, approved text, labelled emails, paraphrases for the sensitivity test |
| `eval/` | Eval, tuning (`tune.py`), frozen packs for comparison, including the email-type pharma pack (`baselines/`), adversarial set, sensitivity test, report, notice and NDR samples, in-Azure runners; results in `eval/results/` |
| `infra/` | `azd` Bicep, the postprovision hook, Exchange scripts |
| `tests/` | Routing, approved text, defences, fail-closed behaviour, holds, notices, gateway, officer API, client certificate, Graph relay, private packs, loop guard |

## Security notes

- **Who can connect.** Three checks, outermost first: an ingress allow-list of Exchange Online's published SMTP ranges (`allowedSmtpSourceRanges`, public Microsoft data; `infra/exo-smtp-ranges.sh` prints the current list), the tenant header (`ALLOWED_TENANT_ID`), and Exchange Online's TLS client certificate (`EXO_CLIENT_CERT`: `log` by default; switch to `require` once the log shows it valid, as the reference deployment did). In our test a client outside the ranges saw the banner and was cut off at its first command; apps in the same Container Apps environment reach the gateway by name unfiltered, which the certificate check covers ([docs/exchange-setup.md](docs/exchange-setup.md#who-can-connect-to-the-gateway)).
- **The certificate check runs after the handshake.** Exchange's certificate has the serverAuth key usage only, which OpenSSL refuses for a client, so the gateway accepts it at the TLS layer and validates the chain and the name in Python. This needs Python's OpenSSL as a shared library (the container image has it); `require` refuses to start without it.
- **Notices: Graph while the relay IP has no reputation.** Until Exchange recognises the gateway on the return leg, it checks the egress IP's reputation, and a new cloud IP is refused (`550 5.7.1 ... Spamhaus` in the test tenant). `NOTICE_TRANSPORT=graph` sends notices from the compliance mailbox instead, with `Mail.Send` scoped to that mailbox.
- **Approved mail: Graph as a stopgap.** The same refusal hits approved mail relayed on 25. `RELAY_TRANSPORT=graph` submits it through Graph `sendMail` as the sender, with an `X-CMG-Approved` header whose value, a Key Vault secret, the routing rule excepts. It is re-submitted rather than relayed, leaves a copy in the sender's Sent Items, needs `Mail.Send` scoped to the field group, and its header is a shared secret to rotate; switch back to `smtp` when the certificate connector is enabled ([docs/exchange-setup.md](docs/exchange-setup.md#approved-mail-over-graph-relay_transportgraph)).
- **No keys.** The managed identity reads the certificate, writes holds and calls the model; Key Vault and storage have public network access off.
- **Every decision leaves a record.** Each checked email gets an audit record before it is sent, returned or held, and each reviewer decision gets one too, in a container that doesn't allow changes or deletes; no email text, no full addresses ([docs/audit-record.md](docs/audit-record.md)).
- **Releasing held mail needs an Entra token.** The officer API checks the signature, tenant, audience, app role and scope on every call, and records the decision maker from the token ([docs/officer-api.md](docs/officer-api.md)).

How to report a problem, the full list of controls and the known limits: [SECURITY.md](SECURITY.md).

## Limits

- **A reference, not a product.** No review screen (the officer API and `python gateway/admin.py` stand in), no idempotent relay, and a return notice can arrive twice if the gateway stops between Graph accepting it and marking it sent.
- **Only mail that passes Exchange transport.** The rule routes mail that a member of the group sends through Exchange Online. In our new test tenant, Exchange Online refuses mail submitted through Microsoft Graph to outside recipients (550 5.7.708, its block on non-interactive sending from new, low-reputation tenants) before transport, so those messages are not sent at all and the rule can't yet be seen acting on them; Outlook and SMTP client submission from the same mailbox are routed through the gateway. Mail sent by another system's own mail service, such as a CRM's email module, never reaches Exchange. Texts, calls and personal phones are outside it.
- **One region, one replica** in the deployed reference. The two-region design is on paper: [docs/high-availability.md](docs/high-availability.md).
- **Partial delivery isn't handled.** If Exchange refuses some recipients on the return leg, the gateway answers 451 and Exchange retries all of them; a permanently bad recipient is retried until Exchange gives up after 24 hours.
- **Redaction is pattern based.** Names after a title or before a clinical credential, email addresses, phone numbers and ten-digit IDs are replaced, for the model and for the reviewer. Other names are not replaced: the model doesn't need them to decide, and no rule we know of requires removing them. Identifiers in other formats get through.
- **Sending on port 25 from Container Apps works in tests but Microsoft calls it unsupported.** For production, send from the same container image on Azure App Service (Linux containers) with VNet integration, where Microsoft supports outbound port 25. App Service can't receive SMTP, so the gateway itself stays on Container Apps and only the outbound relay moves.
- **Before production, harden the deployment:** turn on the alerts and the budget (`azd env set ALERT_EMAIL <address>`, `azd env set BUDGET_USD <amount>`: an alert when the gateway answers 451, when an audit record isn't written, and when the decision model's deployment answers 429); add an alert on the age of held mail, which the reference doesn't have; Key Vault purge protection; an IP restriction on the officer API; and `ALLOWED_TENANT_ID` required with `EXO_CLIENT_CERT=require` as the defaults. The reference leaves these as documented choices so it can be tried in a test tenant.
- **Draft registration's added-sentence mode is not measured.** The evaluation sets measure whole emails; a registered draft a person added to is judged on the added sentences with the rest as context ([docs/draft-registration.md](docs/draft-registration.md#limits)).
- **Microsoft-Decision-1.1 is a hosted model.** Check its data handling and abuse-monitoring terms before sending it real email, even redacted.

All examples are invented. Fernhill Pharma, Quillfield Securities, Product A and the Quillfield Balanced Fund don't exist. Nothing here is legal advice.

## License

Apache-2.0. See [LICENSE](LICENSE).
