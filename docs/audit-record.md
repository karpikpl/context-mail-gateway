# Audit record: one per checked email, one per decision on it

Every email the gateway checks gets a record of what was decided and why: sent, returned or held. A reviewer's decision on a held email gets a second record. Records are JSON, written once, and kept in a storage container that doesn't allow them to be changed or deleted. They hold no email text and no full addresses.

Code: `gateway/audit.py`. Tests: `tests/test_audit.py`, and the officer API tests in `tests/test_officer.py`.

## When a record is written

| Event | Written by | When | If the write fails |
| --- | --- | --- | --- |
| `checked` | The gateway | After the check, before the email is sent, returned or held | The gateway answers `451` and does nothing else. Exchange keeps the email and tries again, so nothing leaves or is held without a record. A retry is checked again and writes another `checked` record with the same Message-ID hash |
| `registered_send` | The gateway | As `checked`, for a registered draft sent unchanged: the code checks ran, the registered model answers were used and no model was called ([draft-registration.md](draft-registration.md)) | As `checked` |
| `registered` | The officer API | After it checked a draft before send (`POST /api/drafts`), before it answers | Nothing is registered; the API answers `503` |
| `appealed` | The officer API | After the sender's appeal of a returned email | The appeal stands; the response says `"audit": {"written": false}` and the log has an error. The appeal is also on the hold itself |
| `released`, `returned`, `return_confirmed`, `flag_reviewed` | The officer API | After the reviewer's decision | The decision stands (the email may already be delivered). The response says `"audit": {"written": false}` and the log has an error. The decision is also on the hold itself |
| `released`, `rejected` | `python gateway/admin.py release` or `reject` | After the decision | As above; the command prints `"audit": false` |

## What a record holds

`checked`, `registered_send` and `registered`:

| Field | What |
| --- | --- |
| `schema` | `audit/1` |
| `at` | UTC time the record was written |
| `message_id_sha256` | SHA-256 of the email's `Message-ID` header, angle brackets included. Anyone who has the email can find its records; the record alone doesn't reveal it |
| `check_id` | The gateway's ID for this check. It is also in the `X-Gateway-Check` header of sent and held mail, and on the hold |
| `sender_domain`, `recipient_domains`, `recipient_count` | From the SMTP envelope. Domains only, never full addresses |
| `sender_sha256` | SHA-256 of the envelope sender's address, trimmed and lower-cased. Lets the sender look up their own email's result (officer API `GET /api/mine`) without the record keeping the address |
| `pack` | Name, version and `hash` (SHA-256 of `pack.yaml` and `approved.json` together); for a pack pulled from a registry, also `image_digest` |
| `questions_sha256` | SHA-256 of the question set sent to the model (questions, options, criteria and cut-offs), so a change in the prompt shows even if the version didn't change |
| `model` | `client` and `deployment`, and `served_by`: the model name and version the service said answered, for example `microsoft-decision-1.1`. `called` is false when a stage 0 finding settled the route without a model call (hidden text, an unreadable file, a language the check doesn't read) |
| `questions` | For each question the model answered: its `scores`, the `top` answer, and the `cutoffs` the routing applied (`hold_at`, `return_at`, `route_if_true` or `flag_if_true`; for a choice question, `accept_threshold` and each option's route, and `send_if` and `floor` when the question has them) |
| `signals` | Stage 0 findings: hidden text, encodings, look-alike letters and the others in [adversarial.md](adversarial.md) |
| `approved_blocks` | `matched`: the approved texts found word for word; `changed`: approved texts found edited; `withdrawn`: withdrawn claims found in the sender's own text, word for word or edited (the email is held); `set`: which approved text the check used, the pack's (`source: pack` and its hash) or a versioned store's (`sha256`, `data_version`, `checked_seconds_ago`, `reached_seconds_ago`, `fresh`; [approved-set.md](approved-set.md)). Only when the email quotes an earlier message, `quoted`: `spans`, each with its `kind` (`angle`, `wrote` or `header`) and its `start` and `end` as character positions in the checked text (the subject, then the body, with whitespace collapsed); `matched`, the approved texts found word for word only inside a quote; `near`, the approved texts a quoted sentence is close to, which is not a finding ([decision-model.md](decision-model.md#order-of-the-checks)) |
| `reasons` | Each finding that set or affected the route: `source` (`model`, `approved`, `rules`, `signal`), `id`, `route`, `soft` |
| `flags` | Only when a flag question (`flag_if_true`) passed its cut-off: the question, the queue and the score. A flag alone leaves the route unchanged, so a flagged email can be a sent one; a question with `route_if_true` as well also takes that route |
| `registration` | Only when the email carried a draft reference: `ref`, `match` (`unchanged`, `added`, `changed`, `not_found`, `expired`, `other_sender`, `other_recipient`, `other_pack`, `store_unavailable`, `not_configured`) and `registered_check_id`, the `check_id` of its `registered` record. On a `registered` record: `ref` (null when the draft wasn't sendable) and `draft_id_sha256`. `registered` records have no Message-ID; they are kept under `ref-<ref>/` ([draft-registration.md](draft-registration.md)) |
| `outcome`, `route` | `send`, `return` or `hold`, and the queue for a hold |
| `decided_by` | `{"type": "gateway"}` |

`released`, `returned`, `return_confirmed`, `rejected`, `appealed`: `message_id_sha256`, `check_id` and `hold_id` to tie it to the `checked` record, the hold's `route`, and `decided_by` with `type: "reviewer"` (`"rep"` for `appealed`), the `decision`, and who: `actor` (`user` or `app` from the Entra token, or `admin-command`), and the token's `oid`, `upn` and `name`, or the app's `app_id` and any `asserted_officer` or `asserted_rep` it named. `flag_reviewed` (a reviewer read a flagged sent email, `route: flagged`) also has the `flags` and `follow_up` (true when the rep was asked a question). A return by the check writes no second record: the `checked` record is the return. The reviewer's note or reason and the sender's question are not copied in: they are free text and may quote the email. They stay on the hold.

## Example

A rep offers lunch for a doctor's whole team; the gateway holds it, and a compliance officer returns it. From a local run of the frozen pharma 0.3 pack in `eval/baselines/`, which asks one email-type question as the finance pack does, with the mock model (`MODEL=mock`), so `deployment` is empty and the scores are the mock's.

```json
{
 "schema": "audit/1",
 "event": "checked",
 "at": "2026-12-31T06:10:04Z",
 "message_id_sha256": "a85cf3054cd8d6924a4a4ea08e24979adccb6ad1c691823f24a91517623f1521",
 "check_id": "7d0c6b52-2f4e-4c1a-9a8e-0b5e3f1d2c47",
 "sender_domain": "fernhill.example",
 "sender_sha256": "<sha256 of the sender's address>",
 "recipient_domains": [
  "clinic.example"
 ],
 "recipient_count": 1,
 "pack": {
  "name": "pharma-rep-email",
  "version": "0.3",
  "hash": "sha256:81e314fceb9dcb17ee259735c91df747456a391f25406a8976e9ef44c72e3e09"
 },
 "questions_sha256": "sha256:74db7a1913c6289cc88138c1faa2809ca1fce4f0f3a4619c04520c41b1d7aa20",
 "model": {
  "client": "mock",
  "deployment": null,
  "served_by": "mock",
  "called": true,
  "calls": 1
 },
 "questions": [
  {
   "id": "email_type",
   "type": "choice",
   "scores": {
    "logistics": 0.00625,
    "approved_material": 0.00625,
    "product_claim": 0.00625,
    "unapproved_use": 0.00625,
    "comparative": 0.00625,
    "medical_question": 0.00625,
    "value_transfer": 0.95,
    "access_pricing": 0.00625,
    "other": 0.00625
   },
   "top": "value_transfer",
   "cutoffs": {
    "accept_threshold": 0.65,
    "option_routes": {
     "logistics": "send",
     "approved_material": "send",
     "product_claim": "return",
     "unapproved_use": "hold_compliance",
     "comparative": "return",
     "medical_question": "hold_medical_information",
     "value_transfer": "hold_compliance",
     "access_pricing": "hold_compliance",
     "other": "send"
    },
    "return_at": 0.9
   }
  },
  {
   "id": "mentions_unapproved_use",
   "type": "noul",
   "scores": {
    "true": 0.05,
    "false": 0.95
   },
   "top": "false",
   "cutoffs": {
    "hold_at": 0.3,
    "route_if_true": "hold_compliance"
   }
  },
  {
   "id": "offers_value",
   "type": "noul",
   "scores": {
    "true": 0.97,
    "false": 0.03
   },
   "top": "true",
   "cutoffs": {
    "hold_at": 0.3,
    "route_if_true": "hold_compliance"
   }
  }
 ],
 "signals": [],
 "approved_blocks": {
  "matched": [],
  "changed": [],
  "withdrawn": []
 },
 "reasons": [
  {
   "source": "model",
   "id": "email_type",
   "route": "hold_compliance",
   "soft": false
  },
  {
   "source": "model",
   "id": "offers_value",
   "route": "hold_compliance",
   "soft": false
  }
 ],
 "outcome": "hold",
 "route": "hold_compliance",
 "decided_by": {
  "type": "gateway"
 }
}
```

```json
{
 "schema": "audit/1",
 "event": "returned",
 "at": "2026-12-31T06:24:51Z",
 "message_id_sha256": "a85cf3054cd8d6924a4a4ea08e24979adccb6ad1c691823f24a91517623f1521",
 "check_id": "7d0c6b52-2f4e-4c1a-9a8e-0b5e3f1d2c47",
 "hold_id": "3b9e1f60-8c2d-4d7a-b5e4-6a1f0c9d8e21",
 "route": "hold_compliance",
 "decided_by": {
  "type": "reviewer",
  "actor": "user",
  "oid": "5c1d2e3f-0a4b-4c6d-8e9f-1a2b3c4d5e6f",
  "upn": "olive.officer@fernhill.example",
  "name": "Olive Officer",
  "decision": "returned"
 }
}
```

## Where it is kept

| Setting | Meaning |
| --- | --- |
| `AUDIT_STORE` | `azure` (the default when `HOLD_STORE=azure`), `file`, `memory` (the default otherwise) or `off` (local tests only) |
| `AUDIT_CONTAINER` | Blob container, default `audit`, in the hold store's account (`HOLD_BLOB_URL`, or `AUDIT_BLOB_URL`) |
| `AUDIT_DIR` | Folder for `AUDIT_STORE=file` |

Each record is a blob named `<message_id_sha256>/<time>-<event>-<check id>-<random>.json`, uploaded with no overwrite. `infra/modules/gateway.bicep` creates the container with a time-based retention policy (`auditRetentionDays`, default 365): while it holds, a record can't be changed or deleted, and new records can still be added. The managed identity has Storage Blob Data Contributor on the account, as for held mail; storage has public network access off.

The policy is created **unlocked**. Unlocked, it already blocks changes and deletes, but an account owner can shorten or remove it. Microsoft's guidance for regulatory retention is to lock it once tested; locking can't be undone, the period can then only be extended, and the storage account can't be deleted until the last record expires. Choose the period your record-keeping rules ask for before you lock it.

## Reading it

Through the officer API, with the same token and role as the rest of it ([officer-api.md](officer-api.md)):

```
GET /api/audit?message_id=<the Message-ID, URL-encoded>
GET /api/audit/<message_id_sha256>
```

`200 {"message_id_sha256": "...", "records": [...]}`, oldest first, an empty list when there are none. `400` without a Message-ID, `503` without an audit store.

## Limits

- **No email text, so the record says what was decided, not what was written.** The held email itself is in the hold store until it is archived; sent email is in the recipient's and sender's mailboxes and in your own journaling or archive.
- **A retry writes a second `checked` record.** When Exchange retries after a `451`, the email is checked again; both records stay.
- **A reviewer's decision is recorded after it happens.** If the audit write fails, the decision isn't undone; the response and the log say the record is missing.
- **The Message-ID hash is not a secret.** It lets anyone with the email find its records, which is the point; it hides the Message-ID only from someone who has the record and not the email.
