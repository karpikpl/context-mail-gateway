# Events to a CRM

A CRM that keeps a record of its users' email with customers can ask the gateway for one event per email it checks, and one more each time a person decides something about that email. The CRM then shows each email's result, including email typed in Outlook, without asking the gateway about it.

Set `EVENTS_URL` (https) and the shared key (`EVENTS_KEY`, or `EVENTS_KEY_SECRET_URI` for a Key Vault secret). With Bicep, `eventsUrl` sets both; the key is the secret `cmg-events-key` in the gateway's vault. Both the gateway and the officer API send events. Code: `gateway/events.py`.

## What an event carries

No text from the email and no address.

| Field | What |
| --- | --- |
| `v`, `event_id`, `at` | Version 2, a new ID per event, the time |
| `kind` | `checked` (on transport), `decided` (release, return, confirmed return), `appealed`, `reviewed` (a flagged email read by a reviewer) |
| `sender`, `recipients` | HMAC-SHA256 fingerprints of the envelope sender and recipients, trimmed and lower-cased, under a key derived from the shared key (`address-fingerprint`) |
| `message_id`, `check_id`, `hold_id` | The email's Message-ID, the check, and the stored email when there is one |
| `outcome`, `route`, `flags` | The check's outcome and route; each flag's question, queue and probability |
| `status`, `reasons`, `returned_by`, `reviewer_note`, `appeal`, `follow_up`, `decided_at` | What the sender may read about their own email, the same view as the officer API's `GET /api/mine` |
| `ref` | The draft reference (`D-...`) when the email had one ([draft-registration.md](draft-registration.md)) |
| `mailer` | The `X-Mailer` or `User-Agent` header, at most 100 characters |

The CRM fingerprints its own contacts' addresses with the same key. It keeps an event only when the sender is one of its users and a recipient is one of that user's contacts, and discards the rest. An event about private email reaches the CRM only as fingerprints it can't match.

## Signature

Each request has `X-Gateway-Signature: t=<unix time>,v1=<hex>`: HMAC-SHA256 over `<t>.<body>` under a key derived from the shared key (`event-signature`). The CRM checks the signature and that `t` is recent, and treats `event_id` as the key for repeats.

## Delivery

Events wait in a queue in memory and are sent in order by a worker thread. A failed post is retried with back-off (2 s doubling, at most 5 minutes apart) for `EVENTS_RETRY_HOURS` (24). A `400`, `409` or `422` answer drops the event. The queue holds at most `EVENTS_QUEUE_MAX` (10,000) events; past that the oldest is dropped and logged. A restart loses the events still queued.

An event never changes what happens to an email: it is built after the gateway has answered Exchange, and any failure in building or sending it is logged and ignored. The audit record stays the durable record of every check.

## A link from the rep's notice

A pack's notice can link a returned email to the CRM: `notice.review_url`, with `{message_id}` (the email's Message-ID, URL-encoded) and `{ref}`, labelled `notice.review_label` ("Ask for a review"). It shows on a returned notice only, not on a held one or on a return confirmed after a review. The CRM finds the email by its Message-ID from the events and offers the review there; the gateway's officer API takes the review as an appeal (`POST /api/appeals`).
