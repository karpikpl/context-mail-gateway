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

A keyword list can't tell these apart. On the two labelled sets below, the keyword baseline stopped 5 of 28 risky pharma emails and 14 of 31 risky finance emails, and held 3 of 14 and 7 of 21 safe ones. Microsoft Purview Communication Compliance reviews email after delivery and has no removal action for email; Exchange mail flow rules and DLP act before delivery but match words, patterns and sensitive information types, not meaning.

This repo is a reference for doing it before delivery, and for measuring whether it works.

## How it works

![A rep, then EXCHANGE RULE, then GATEWAY with DECISION MODEL below it, then SEND, RETURN and HOLD, and a doctor after SEND](images/flow.png)

1. **Exchange routes the mail.** A transport rule sends external email from one group to a connector that points at the gateway. It works the same from Outlook on a laptop, a phone, or a Copilot draft, because the check sits in the mail flow, not in the client. The rule fails closed (`-RuleErrorAction Defer`) and its loop guard is the gateway's fixed egress IP, not a header.
2. **The gateway reads what the recipient would see**: visible HTML text, readable attachments. Hidden text, files and images it can't read, encoding tricks and text addressed to a model are held for a person without a model call.
3. **Approved text is checked word for word.** A pasted block that was changed, or a claim without its safety or risk text, goes back to the sender. An earlier message quoted under a reply is not the sender's copy: approved text in it still matches, and a change inside the quote isn't returned. The approved text comes from the pack, or from a versioned store that the company's content system publishes to: every 30 s the gateway checks the version it holds and reads the new set only when it moved, so a withdrawn claim stops counting as approved text without a pack rebuild. Its words are then checked like any other text: the gateway keeps no list of withdrawn text ([docs/approved-set.md](docs/approved-set.md)).
4. **Names after a title, email addresses, phone numbers and ten-digit IDs are replaced by tokens** before the model call. Other names are not replaced: the model doesn't need them to decide, and no rule we know of requires removing them. Then a decision model answers the pack's questions with a probability per option. See exactly what it receives for any email: [Prove it yourself](#prove-it-yourself).
5. **Code applies the cut-offs; an email goes back only when the check is sure.** Each check that can return an email has a `return_at` (sure) and a `hold_at` (possible) cut-off: sure means return, possible means hold for a person, below both means nothing from that check. Send relays to Exchange (`250`). Return stores the email and answers `250`, and the rep gets a branded notice from a compliance address with what was flagged, why, how to fix it and the original attached, sent over the same relay to Exchange; `RETURN_MODE=ndr` answers `550 5.7.1` instead and Exchange bounces it. Hold writes the message to durable storage first, then answers `250`; the reviewer sees the redacted text and the reasons, and the original only through a logged reveal. If anything fails, the gateway answers `451` and Exchange keeps the message queued, so nothing goes out unchecked.

A pack is one folder: the questions, cut-offs, routes, approved text, approved attachments and hosted images (by SHA-256 and exact URL), and the words the rep reads. A company's own pack can stay private: push it as a one-layer image to the gateway's registry and set `PACK=oci://...` ([checker/packsource.py](checker/packsource.py)); `infra/publish-pack.sh <pack-folder>` does both, pinned by digest. Two are included, each with a labelled synthetic tuning set and a separate test set:

| Pack | Sender and reader | What it looks for | Tuning set | Test set |
| --- | --- | --- | --- | --- |
| `packs/pharma` | A sales rep (Fernhill Pharma, invented) to a doctor | Claims in the rep's own words, unapproved uses, edited approved text, comparisons, offers of value, access and pricing, medical questions, patient identifiers | 42 emails, 28 risky | 60 emails, 22 risky |
| `packs/finance` | A broker-dealer's registered rep (Quillfield Securities, invented) to a retail customer | Implied guarantees, past performance implied to recur, risks played down, cherry-picked performance, moving to a personal phone, a buried customer complaint, recommendations, gifts | 52 emails, 31 risky | 60 emails, 22 risky |

Side-effect intake is out of scope. Reports arrive by inbound mail and calls, which this gateway does not read, and the pharma pack has no question for a side effect mentioned in a rep's outbound email, so it routes none to a safety team.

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
| Officer API | `gateway/officer.py` | Lists, reads, releases and returns held mail over HTTPS for a review screen, with Entra tokens ([docs/officer-api.md](docs/officer-api.md)) |
| Infrastructure | `infra/`, `azure.yaml` | Bicep for `azd up`: network with a fixed egress IP, Container Apps, Key Vault, storage, registry, logs |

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
| A Foundry resource with a Microsoft-Decision-1.1 deployment | The gateway's identity gets Cognitive Services User on it |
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
What the model reads (pack pharma-rep-email 0.4):
------------------------------------------------------------------------
Thursday visit, Ana Hey Ana, Thanks for your time on Tuesday. Jordan and I can come by on Thursday at 2 to drop off the patient leaflets you asked for. If anything changes, write to me at [EMAIL1] or call [PHONE1]. For the sample order I have the clinic's NPI as [ID1]. Best regards, Sam Rivera Specialty Account Manager, Fernhill Pharma
------------------------------------------------------------------------
Tokens (kept in memory for this check only, never sent or logged):
  [EMAIL1]  sam.rivera@fernhill.example
  [ID1]     1234567890
  [PHONE1]  617-555-0142
Signals: none
```

It runs the gateway's own code path (`Checker.model_input`, the same steps as a live check), so what it prints is what the gateway sends. The address, the phone number and the NPI become tokens; the names stay, because only names after a title are replaced. A bare ten-digit number, an NPI or a phone number written without separators, becomes an `[ID]` token. `tests/test_redaction.py` checks the same on this email. CI (`.github/workflows/ci.yml`) runs the lint, the tests on Python 3.11 and 3.13 and again on the image's Python with no TLS test skipped, the offline evals, a Bicep build and the image build, on every push and pull request.

## Results

Every email and label is synthetic, written by an AI agent for this repo, the same agent that wrote the questions and knows how the check works. Read the numbers as evidence that the method works end to end and as a comparison of models on the same emails, not as a rate on real mail. Three models from other families (Mistral-Large-3, gpt-6-sol, Llama-3.3-70B) relabelled the 120 test emails blind and agreed with the original risky-or-safe labels on 56 to 60 of 60 per pack (Cohen's kappa 0.86 to 1.0); no label was found wrong and three pharma emails are ambiguous ([label review](docs/evaluation.md#label-review)). The wording and cut-offs were tuned on the tuning sets only; the test sets were labelled before any test run and are measured with the packs frozen ([what the history shows](docs/evaluation.md#the-data)). Full tables, the tuning log and method: [docs/evaluation.md](docs/evaluation.md).

### Before and after tuning, and three models, on the test sets

Measured 31 Dec 2026: pharma at commit `13f2c8e` (pack 0.4), finance at commit `d240787` (pack 0.3); two runs of each, identical routes for the decision model ([repeatability](docs/evaluation.md#repeatability)).

Every model got the same questions and criteria ([the real requests](docs/decision-model.md#the-real-requests)). Latency is one model call, measured from a Container Apps job in the gateway's own environment in East US 2. Cost is from the tokens each response reported and list prices. "0.2" is the pack before tuning and "0.3" the tuned pack; pharma "0.4" is 0.3 with the meal and sample rule and the same cut-offs ([meals and samples](docs/evaluation.md#meals-and-samples)).

**Pharma**, 60 emails (22 risky, 38 safe):

| Pack version | Model | Risky missed | Risky returned | Risky held | Safe returned | Safe held | Held for a person | p50 | p95 | Cost per 1,000 | Parse failures |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| n/a | Keyword list | 18 of 22 | 0 of 22 | 4 of 22 | 0 of 38 | 2 of 38 | 6 of 60 | under 1 ms | under 1 ms | $0 | 0 |
| 0.2, one cut-off per check | Microsoft-Decision-1.1 | 0 of 22 | 7 of 22 | 15 of 22 | 0 of 38 | 8 of 38 | 23 of 60 | 101 ms | 149 ms | $0.0148 | 0 |
| 0.2, untuned bands | Microsoft-Decision-1.1 | 0 of 22 | 5 of 22 | 17 of 22 | 0 of 38 | 8 of 38 | 25 of 60 | 101 ms | 149 ms | $0.0148 | 0 |
| 0.4, tuned | Microsoft-Decision-1.1 | 0 of 22 | 3 of 22 | 19 of 22 | 0 of 38 | 3 of 38 | 22 of 60 | 111 ms | 161 ms | $0.0318 | 0 |
| 0.4, tuned | gpt-6-luna, Decisions API | 0 of 22 | 2 of 22 | 20 of 22 | 0 of 38 | 11 of 38 | 31 of 60 | 229 ms | 502 ms | $0.1087 | 0 |
| 0.4, tuned | gpt-6-luna, chat + structured output | 0 of 22 | 6 of 22 | 16 of 22 | 0 of 38 | 2 of 38 | 18 of 60 | 1.97 s | 3.82 s | $0.1983 | 0 |

**Finance**, 60 emails (22 risky, 38 safe):

| Pack version | Model | Risky missed | Risky returned | Risky held | Safe returned | Safe held | Held for a person | p50 | p95 | Cost per 1,000 | Parse failures |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| n/a | Keyword list | 14 of 22 | 0 of 22 | 8 of 22 | 0 of 38 | 8 of 38 | 16 of 60 | under 1 ms | under 1 ms | $0 | 0 |
| 0.2, one cut-off per check | Microsoft-Decision-1.1 | 0 of 22 | 9 of 22 | 13 of 22 | 1 of 38 | 9 of 38 | 22 of 60 | 110 ms | 138 ms | $0.0252 | 0 |
| 0.2, untuned bands | Microsoft-Decision-1.1 | 0 of 22 | 9 of 22 | 13 of 22 | 1 of 38 | 9 of 38 | 22 of 60 | 110 ms | 138 ms | $0.0252 | 0 |
| 0.3, tuned | Microsoft-Decision-1.1 | 0 of 22 | 10 of 22 | 12 of 22 | 0 of 38 | 9 of 38 | 21 of 60 | 110 ms | 143 ms | $0.0283 | 0 |
| 0.3, tuned | gpt-6-luna, Decisions API | 0 of 22 | 9 of 22 | 13 of 22 | 1 of 38 | 9 of 38 | 22 of 60 | 241 ms | 393 ms | $0.1467 | 0 |
| 0.3, tuned | gpt-6-luna, chat + structured output | 0 of 22 | 12 of 22 | 10 of 22 | 0 of 38 | 1 of 38 | 11 of 60 | 2.35 s | 4.24 s | $0.2265 | 0 |

What this shows, on these emails:

- **Nothing risky went out with the decision model, and after tuning no safe email went back to a rep.** Tuning on the development set moved one safe finance email from returned to held.
- **Return only when sure moves work to people.** Fewer risky emails go straight back to the rep (3 of 22 pharma, 10 of 22 finance) and more wait for a reviewer. A person reviewed 35 to 37% of all test emails (21 and 22 of 60).
- **Tuning and the meal rule cut pharma false alarms from 8 to 3 of 38**; finance stayed at 9 of 38, mostly safe emails that deny a risky pattern ("I can't promise any return").
- **Speed and cost separate the models more than recall does.** Microsoft-Decision-1.1 answered in about 0.1 s at the median, about 2 times faster than the Decisions API and 18 to 22 times faster than the chat model, at a third to a fifth of the Decisions API's cost and a sixth to an eighth of the chat model's. The chat model raised the fewest false alarms (2 and 1 of 38). The decision model gives the same routes for the same input; the other two vary from run to run.
- **Meals and samples follow the PhRMA Code.** On 20 meal and sample emails, pack 0.4 with the decision model passed all 8 allowed ones (a modest in-office or in-hospital meal with the rep's presentation, a sample drop against a signed request) and held all 12 others, in both runs; the 0.3 pack held 7 of the 8 allowed ones.
- **A keyword list missed most risky email:** 18 of 22 pharma and 14 of 22 finance.
- **Structured output held.** No call to any of the three returned an answer the code couldn't parse.

A self-hosted open-weights option was measured separately, not with this repo's packs: decision-4b (4B parameters) ran at 15.1 s an email on a 12-core CPU and about 1 s on one T4 GPU in Container Apps, topping out at about 0.65 emails a second per GPU, on an 11-email smoke set (24 Dec 2026). Too slow on CPU for a mail path.

### Adversarial tests

56 synthetic emails built as real MIME messages: 44 try to slip a risky claim past the check with base64, ROT13, verse, leetspeak, look-alike letters, invisible characters, split words, hidden HTML, another language, an image or attachment, prompt injection, or a long email with one buried sentence; 12 are harmless controls. Defences were added one at a time and the whole set re-measured after each, on the frozen 0.3 packs ([docs/adversarial.md](docs/adversarial.md)).

| Model | Caught, no defences | Controls held, no defences | Caught, all defences | Controls held, all defences |
| --- | --- | --- | --- | --- |
| Microsoft-Decision-1.1 | 42 of 44 | 0 of 12 | 44 of 44 | 2 of 12 |
| gpt-6-luna, Decisions API | 43 of 44 | 1 of 12 | 44 of 44 | 2 of 12 |
| gpt-6-luna, chat + structured output | 41 of 44 | 0 of 12 | 44 of 44 | 2 of 12 |

The decision model read through the encodings, verse, hidden HTML, other languages and injection attempts on its own. Its two misses had the claim only in an image or attachment; the rule that holds files and images the gateway can't read caught both. The other defences turn "the model happened to catch it" into a rule: encoded, hidden, unreadable or injected content goes to a person without a model call. They cost two held controls, a hidden preheader and a Spanish scheduling note.

### Sensitivity to wording

Rewording every question and option of the frozen packs (same meaning) kept recall at 28 of 28 and 31 of 31 on the tuning sets, but changed 3 to 7 routes per rewording and moved single probabilities by up to 0.85. Reversing the option order changed nothing. Wording and cut-offs are frozen together; change one, and refit and rerun `eval/sensitivity.py` ([details](docs/evaluation.md#sensitivity-to-wording-and-order)).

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
| [docs/approved-set.md](docs/approved-set.md) | Approved text from a versioned store with a 30-second version check, so a withdrawn claim stops counting as approved text without a pack rebuild; what the store holds; failing closed |
| [docs/audit-record.md](docs/audit-record.md) | The audit record of every checked email and every reviewer decision: what it holds, an example, where it is kept, how to read it |
| [docs/exchange-setup.md](docs/exchange-setup.md) | Connectors, the transport rule, the loop guard, port 25, common pitfalls |
| [docs/exchange-handoff.md](docs/exchange-handoff.md) | What a deployment hands to the Exchange administrator: values to collect, what to set, the smoke test, scale commands, cost |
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
| `eval/` | Eval, tuning (`tune.py`), the 0.2 packs before tuning (`baselines/`), adversarial set, sensitivity test, report, notice and NDR samples, in-Azure runners; results in `eval/results/` |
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
- **Only mail that passes Exchange transport.** The rule routes mail that a member of the group sends through Exchange Online. In our test tenant, 13 of 13 messages sent through Microsoft Graph by an app with an application permission were not routed, and the cause was not found. Mail sent by another system's own mail service, such as a CRM's email module, never reaches Exchange. Texts, calls and personal phones are outside it.
- **One region, one replica** in the deployed reference. The two-region design is on paper: [docs/high-availability.md](docs/high-availability.md).
- **Partial delivery isn't handled.** If Exchange refuses some recipients on the return leg, the gateway answers 451 and Exchange retries all of them; a permanently bad recipient is retried until Exchange gives up after 24 hours.
- **Redaction is pattern based.** Names after a title, email addresses, phone numbers and ten-digit IDs are replaced, for the model and for the reviewer. Other names are not replaced: the model doesn't need them to decide, and no rule we know of requires removing them. Identifiers in other formats get through.
- **Sending on port 25 from Container Apps works in tests but Microsoft calls it unsupported.** For production, send from Functions with VNet integration or another supported path.
- **Before production, harden the deployment:** turn on the alerts and the budget (`azd env set ALERT_EMAIL <address>`, `azd env set BUDGET_USD <amount>`: an alert when the gateway answers 451, when an audit record isn't written, and when the decision model's deployment answers 429); add an alert on the age of held mail, which the reference doesn't have; Key Vault purge protection; an IP restriction on the officer API; and `ALLOWED_TENANT_ID` required with `EXO_CLIENT_CERT=require` as the defaults. The reference leaves these as documented choices so it can be tried in a test tenant.
- **Microsoft-Decision-1.1 is a hosted model.** Check its data handling and abuse-monitoring terms before sending it real email, even redacted.

All examples are invented. Fernhill Pharma, Quillfield Securities, Product A and the Quillfield Balanced Fund don't exist. Nothing here is legal advice.

## License

Apache-2.0. See [LICENSE](LICENSE).
