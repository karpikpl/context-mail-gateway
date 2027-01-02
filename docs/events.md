# Events to a CRM

A CRM that keeps a record of its users' email with customers can ask the gateway for one event per email it checks, and one more each time a person decides something about that email. The CRM then shows each email's result, including email typed in Outlook, without asking the gateway about it.

The gateway writes each event to an Azure Storage queue. The CRM reads the queue. No app holds a key or a connection string, and the gateway never calls the CRM:

- the gateway and the officer API write, each with its own managed identity (Storage Queue Data Message Sender on the events queue);
- the CRM reads with its own (Storage Queue Data Message Processor on the events queue, Message Sender on the poison queue);
- the storage account has shared-key access and public network access off. Each side reaches it through a private endpoint in its own network.

Set `EVENTS_QUEUE_URL` (https) and `EVENTS_FINGERPRINT_KEY` (the Key Vault key's ID, with its version). With Bicep, `events=on` makes both (`infra/modules/events.bicep`), and `eventsConsumerPrincipalId` gives the CRM's identity its roles. Code: `gateway/events.py`.

## What an event carries

No text from the email and no address.

| Field | What |
| --- | --- |
| `v`, `event_id`, `at` | Version 3, a new ID per event, the time |
| `kind` | `checked` (on transport), `decided` (release, return, confirmed return), `appealed`, `reviewed` (a flagged email read by a reviewer) |
| `sender`, `recipients` | Fingerprints of the envelope sender and recipients, trimmed and lower-cased: HMAC-SHA256 of the address's SHA-256, as 64 hex characters |
| `message_id`, `check_id`, `hold_id` | The email's Message-ID, the check, and the stored email when there is one |
| `outcome`, `route`, `flags` | The check's outcome and route; each flag's question, queue and probability |
| `status`, `reasons`, `returned_by`, `reviewer_note`, `appeal`, `follow_up`, `decided_at` | What the sender may read about their own email, the same view as the officer API's `GET /api/mine` |
| `ref` | The draft reference (`D-...`) when the email had one ([draft-registration.md](draft-registration.md)) |
| `mailer` | The `X-Mailer` or `User-Agent` header, at most 100 characters |
| `traceparent` | The W3C trace context of the `enqueue event` span, so the CRM's telemetry can join the email's trace |

The queue message is the event as JSON, base64-encoded.

## Fingerprints

A fingerprint is Key Vault's `sign` with the HS256 algorithm over the SHA-256 digest of the address (Key Vault's HS256 takes a 32-byte value), using an `oct-HSM` 256-bit key in a Key Vault Premium vault. The key is made with `sign` and `verify` only, is not exportable, and never leaves the HSM. The gateway and the CRM each call `sign` with their managed identity (Key Vault Crypto User on that key only), through a private endpoint. HMAC is deterministic, so both sides get the same fingerprint for the same address.

The CRM fingerprints its own contacts with the same key. It keeps an event only when the sender is one of its users and a recipient is one of that user's contacts, and discards the rest. An event about private email reaches the CRM only as fingerprints it can't match.

The gateway computes fingerprints in the events worker thread, after it has answered Exchange, never on the mail path. It keeps each address's fingerprint in memory for `EVENTS_FINGERPRINT_TTL` seconds (900). `EVENTS_FINGERPRINT_KEY` names one key version, so both sides use the same one. A new key version changes every fingerprint: deploy it to the gateway and the CRM together.

Limits and prices, read 2 Jan 2027:

| What | Value | Source |
| --- | --- | --- |
| `oct-HSM` keys | Premium vaults only; 128, 192 or 256 bits; HS256, HS384 and HS512 for sign and verify | Microsoft Learn, "Key types, algorithms, and operations" |
| Throttling | 2,000 transactions per 10 seconds per vault for `oct-HSM` keys (all operations but create and release); five times that per subscription | Microsoft Learn, "Azure Key Vault service limits" |
| Vault | No vault fee for Standard or Premium | Azure pricing page, Key Vault |
| Premium HSM-protected key | USD 1 per key per month (RSA 2,048-bit); USD 5 per key per month for the first 250 "advanced" keys. Only keys used in the last 30 days are charged | Azure Retail Prices API, East US 2 (the pricing page fills in its numbers in the browser) |
| Key operations | USD 0.03 per 10,000 (RSA 2,048-bit); USD 0.15 per 10,000 ("advanced key operations") | Same |
| Queue | USD 0.004 per 10,000 operations, USD 0.0562 per GB a month (Queues v2, ZRS) | Same |
| Private endpoint | USD 0.01 an hour each | Same |

The price list doesn't name `oct-HSM`. At the higher rate, one key and 100,000 signs a month cost USD 6.50. A region's events add four private endpoints (queue and vault, from the gateway's network and the CRM's), about USD 29 a month.

## Delivery

Events wait in a queue in memory and are written in order by a worker thread. A failed write, or a fingerprint that can't be computed, is retried with back-off (2 s doubling, at most 5 minutes apart) for `EVENTS_RETRY_HOURS` (24). A `400` or `413` answer drops the event. The memory queue holds at most `EVENTS_QUEUE_MAX` (10,000) events; past that the oldest is dropped. A restart loses the events still in memory. Every dropped or refused event counts in the `gateway.events` metric, and the `cmg-events-dropped` alert fires on it ([observability.md](observability.md)).

Messages in the Storage queue never expire (`messagettl=-1`). A CRM that is down reads them when it is back. The CRM deletes a message once it has applied it, and moves one it has failed to apply several times to the poison queue (`cmg-events-poison`).

A queue doesn't keep order. The CRM applies events "latest wins": it keeps the time of the last event it applied to an email and ignores an older one's status and reasons, so a `checked` event read after a `decided` one doesn't undo the decision. `event_id` is the key for repeats: a message read twice is applied once.

An event never changes what happens to an email: it is built after the gateway has answered Exchange, and any failure in building, fingerprinting or writing it is logged and ignored. The audit record stays the durable record of every check.

## Two regions

Each region has its own zone-redundant storage account and queue, and its gateway and officer API write only to that queue. The CRM reads every region's queue (a list of queue URLs) and writes to its own primary database. Because apply is idempotent by `event_id` and latest wins, a duplicate or a replay is harmless, and a region that is down holds its own events until it is back.

Both regions must sign with the same key. The second region reaches the first region's vault through a private endpoint from its own network, or holds a restored backup of the key in a vault of its own (a backup restores only within the same Azure geography and subscription).

## A link from the rep's notice

A pack's notice can link a returned email to the CRM: `notice.review_url`, with `{message_id}` (the email's Message-ID, URL-encoded) and `{ref}`, labelled `notice.review_label` ("Ask for a review"). It shows on a returned notice only, not on a held one or on a return confirmed after a review. The CRM finds the email by its Message-ID from the events and offers the review there; the gateway's officer API takes the review as an appeal (`POST /api/appeals`).
