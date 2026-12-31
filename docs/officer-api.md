# Officer API: held mail over HTTPS, for a review screen

The gateway holds an email for a person when a check needs one. Until now the person was a command-line job (`gateway/admin.py`). This API lets a review screen, such as a CRM's held-email page, work from the same hold store: list what is waiting, read one hold, release it, or return it to the rep with a reason. Every decision records who made it, taken from the caller's Entra token, not from a field the caller types.

Status: contract. The server is `gateway/officer.py`; it runs as a second container app in the gateway's environment. The app registration: `infra/officer-app.sh`.

## Where it runs

| What | Value |
| --- | --- |
| Process | `python -m gateway.officer`, same image and settings as the gateway (hold store, delivery, certificate, notices) |
| Host | A second container app, `cmg-officer`, in the gateway's Container Apps environment, on the same Dedicated profile. Release relays to Exchange, so it must leave by the gateway's fixed egress IP, like approved mail |
| Ingress | HTTPS, external, target port 8080. Base URL: `azd env get-value OFFICER_API_URL` |
| Hold store | The same blob container and table as the gateway (private endpoints), read and written with the gateway's managed identity |

## Who may call it

Every call except `GET /healthz` needs `Authorization: Bearer <Entra access token>` for the officer API's app registration (audience `api://<officer-api-client-id>` or the client ID). The API checks the signature, issuer (the tenant in `OFFICER_API_TENANT_ID`), audience and expiry, then:

| Caller | Token | Must contain | Recorded as the decision maker |
| --- | --- | --- | --- |
| A signed-in compliance officer, through the review screen (recommended) | Delegated: the screen asks for scope `api://<officer-api-client-id>/Holds.Access` for the signed-in user (authorization code or on-behalf-of flow) | `scp` includes `Holds.Access` and `roles` includes `Holds.Review`. Assign the app role to the compliance officers' group | `{"type": "user", "oid", "upn", "name"}` from the token |
| An app or managed identity, for example a test runner | App-only (client credentials) | `roles` includes `Holds.Review` and no `scp`. Assign the app role to the app's service principal | `{"type": "app", "oid", "app_id"}` from the token. If the body names an `officer`, it is stored as `asserted_officer`, marked as not authenticated |

No role, or a delegated token without the scope: `403`. Entra refuses a scope and an app role with the same value, hence two names. No token, a bad one or one for another tenant: `401`. The app role `Holds.Review` allows both users and applications (`allowedMemberTypes: ["User", "Application"]`).

## Endpoints

All bodies are JSON (`Content-Type: application/json`). Times are ISO 8601 UTC.

### `GET /api/holds`

What is waiting, oldest first.

| Query | Default | Meaning |
| --- | --- | --- |
| `status` | `pending` | `pending` or `all` |
| `limit` | `100` | At most 500 |

`200`:

```json
{
  "holds": [
    {
      "id": "3f1c9a52-8d47-4b0e-9a61-2c5e7d1b40aa",
      "status": "pending",
      "received": "2026-12-30T05:47:31Z",
      "route": "hold_compliance",
      "subject": "Dinner next week with Dr. [NAME1]",
      "check_id": "0b6f2c1e-...",
      "message_id": "<...@...>",
      "pack": "pharma",
      "pack_version": "0.3",
      "sender": "rep@<your-domain>",
      "recipients": {"count": 1, "domains": ["<doctor-domain>"],
                     "to": [{"name": "Dr. Ana Moss", "address": "ana.moss@<doctor-domain>"}], "cc": [], "other": []},
      "reasons": [
        {"source": "model", "rule": "email_type", "rules": ["email_type", "offers_value"], "route": "hold_compliance",
         "title": "An offer of something of value",
         "why": "By company policy, Compliance checks offers of value to a doctor before they are sent. Anything given to win prescriptions is an Anti-Kickback Statute risk. The PhRMA Code allows a rep's meal only when it is modest, in the office or hospital, with an informational presentation, and with no guests or entertainment. Payments may be reportable under Open Payments, and samples need the doctor's signed request.",
         "fix": "Remove the offer, or arrange it through the company's approved process for meals and speaker programs. A modest meal in the doctor's office or hospital with your presentation, and samples the doctor requested in writing, are fine. Compliance will review this email.",
         "detail": "email type value_transfer at 0.96; offers_value at 1.00, threshold 0.30", "blocks": [],
         "flagged": "An offer of something of value", "soft": false}
      ],
      "decision": null
    }
  ]
}
```

- Each reason is one finding, in plain words for the reviewer: `title` (what was found), `why` (why it matters), `fix` (what the rep should change; empty when there is nothing for the rep to do). They come from the pack: its `reason_text` mapping for the model's findings, otherwise the words the pack or the check already gives. `detail` keeps what the check computed (the model's answer and score, the rule's own text) for audit; don't show it as the reason. Two checks that found the same thing share one reason: `rules` lists them. `blocks` lists the approved blocks a finding is about, by ID (`["PA-ISI-01"]` for changed approved text; empty otherwise), for a technical view: the title names a block in words when the pack gives it a `name`. `flagged` is the same as `title`, kept for callers written before 30 Dec.
- `rule` is the first check that set the route: a question ID from the pack (`source: model`), a rule ID (`rules`), an approved-text block ID (`approved`) or a signal such as hidden text (`signal`).
- `subject` is the email's subject, redacted like the body: names with a title, email addresses, phone numbers and ten-digit IDs become tokens. Its tokens are numbered on their own, so `[NAME1]` in the subject need not be `[NAME1]` in `redacted_text`.
- `sender` is the rep. `recipients` says who receives the email if it is released: `to` and `cc` from the email's headers, each `{name, address}`, and `other`, any envelope recipient the headers don't show (a Bcc), with an empty name. `count` and `domains` summarise all of them. Every caller holds `Holds.Review`, the role that may release to these people, so the addresses are shown in full.
- `message_id` is the email's own `Message-ID`, so a screen can match the hold to the email it sent.

### `GET /api/holds/{id}`

One hold: everything in the list item, plus:

- `redacted_text`: the body as the recipient reads it, with its line and paragraph breaks, spaces collapsed within a line, names that have a title, email addresses, phone numbers and ten-digit IDs replaced by tokens such as `[NAME1]` and `[EMAIL1]`. The subject is not in it (it is `subject`), and neither is text hidden from the reader. It is derived from the stored original when it is read, so every hold shows it, older ones included. Its tokens are numbered on their own.
- `model_text`: what the decision model read, for audit: one line, the subject first, approved text as `[APPROVED:<id>]` markers. `null` for holds stored before 29 Dec 2026.

The original is not returned. `404` if there is no such hold. If the stored original can't be read, `redacted_text` falls back to `model_text`, and `text_note` says so when neither exists; an empty string means the email had no readable text.

### `POST /api/holds/{id}/release`

Sends the held email on. The gateway relays the stored original to Exchange over its return leg (the path approved mail takes), with the audit header changed to `released; id=<hold id>`. Exchange signs and delivers it as it does approved mail.

A released email can still land in the recipient's junk folder: that is the recipient's spam filter judging the content, not the route. In a test tenant on 30 Dec 2026, a held email released by the command-line job reached the recipient with SPF, DKIM (the sender's domain), DMARC and composite authentication all passing, the same as an approved email that reached the inbox, and was filed as junk with spam confidence level 5 (`SFV:SPM`). It offered the doctor a meal, the reason it was held, and was released ten hours after it was written.

Body (all optional):

```json
{"note": "Checked with the rep: the lunch is a registered programme event", "officer": "only for app callers"}
```

`200`: the hold with `status: "released"` and

```json
"decision": {
  "action": "release", "at": "2026-12-30T16:02:11Z",
  "by": {"type": "user", "oid": "…", "upn": "officer@<your-domain>", "name": "…"},
  "note": "…",
  "delivery": {"transport": "SmtpRelay", "reply": "250 2.6.0 <…> Queued mail for delivery"}
}
```

| Error | When | The hold |
| --- | --- | --- |
| `409 already_decided` | Released or returned before; the body has the earlier `decision` | Unchanged |
| `502 delivery_failed` | Exchange or Graph did not take it; the body has the reply | Still pending, safe to retry |
| `404 not_found` | No such hold | |

### `POST /api/holds/{id}/return`

Does not send the email. The rep gets the gateway's branded notice ("Your email was not sent") from the compliance mailbox, with the reviewer's reason first, then every finding of the check, the ones that set the route first, in the same words the reviewer reads (`title` as "Flagged", `why`, `fix`; never the model's scores), and the original attached. Every finding, not only the route's: a rep who fixed only the medical question would be returned again for changed safety text. The notice is queued in the same store and sent by the gateway's notice worker within about `NOTICE_POLL_SECONDS`.

Body:

```json
{"reason": "Please remove the offer of lunch and send again without it", "officer": "only for app callers"}
```

`reason` is required, 1 to 1,000 characters; it is shown to the rep. `200`: the hold with `status: "returned"` and a `decision` with `action: "return"`, `reason` and `notice_id`. `400 reason_required`, `404`, `409` as above.

### `GET /api/audit?message_id=...` and `GET /api/audit/{sha256}`

The audit records for one email: the gateway's `checked` record and any reviewer decisions, oldest first. Pass the `Message-ID` header (URL-encoded, with or without angle brackets) or its SHA-256. No email text and no full addresses. Format and an example: [audit-record.md](audit-record.md). `200 {"message_id_sha256": "...", "records": [...]}`, `400` without a Message-ID, `503` without an audit store.

### `GET /healthz`

No token. `200 {"ok": true}` when the hold store answers, `503` when it does not.

## Errors

Every error body is `{"error": "<code>", "message": "<plain words>"}`. Codes: `unauthenticated` (401), `forbidden` (403), `not_found` (404), `already_decided` (409), `reason_required` (400), `bad_request` (400), `delivery_failed` (502), `store_unavailable` (503).

## What it records

On the hold: `decision`, `decided_by` (the `upn`, or `app:<app_id>`) and the full `decision` object above in its record. In the audit store: a `released` or `returned` record with who decided ([audit-record.md](audit-record.md)); the release and return responses say whether it was written (`"audit": {"written": true}`). In the log: one line per decision with the hold ID, action, actor type and actor ID, never the email's text or addresses. Reads are logged with the actor and hold ID.

## Not in this API

- **Reveal the original.** It stays a separate, logged command-line action (`admin.py reveal`) that needs a reason.
- **Edit and send.** A reviewer who wants a change returns the email with a reason; the rep sends a new one, which is checked again.
- **Bulk actions, paging tokens, webhooks.** A screen polls `GET /api/holds`.

## Settings

| Setting | Meaning |
| --- | --- |
| `OFFICER_API_TENANT_ID` | The Entra tenant whose tokens are accepted |
| `OFFICER_API_AUDIENCE` | Comma-separated accepted audiences: the app ID URI and the client ID |
| `OFFICER_API_ROLE` | Default `Holds.Review` (the app role) |
| `OFFICER_API_SCOPE` | Default `Holds.Access` (the delegated scope) |
| `OFFICER_API_PORT` | Default `8080` |
| `OFFICER_API_AUTH` | `entra` (default). `off` only for local development; it refuses to start with `off` when `HOLD_STORE=azure` |

The hold store, delivery and notice settings are the gateway's own ([operator guide](operator-guide.md#settings)).
