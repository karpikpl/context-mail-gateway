# Approved set: approved text from a versioned store, with a version check

The gateway passes approved text word for word and returns an email whose approved text was changed. It holds an email that still carries a claim the company has withdrawn, when the set lists it. Where that text comes from:

| Source | When to use it | A withdrawn claim stops counting as approved text |
| --- | --- | --- |
| The pack's `approved.json` | Approved text changes rarely, and a pack rebuild is part of every change | When the rebuilt pack is deployed |
| A versioned store (`APPROVED_SET_URL`) | The company withdraws or changes approved text at short notice, for example a claim pulled after a label update | At the gateway's next version check after the company's content system publishes the change: within about 30 s, by default |

With a store, the pack still supplies everything else: the questions, cut-offs, routes, notices and approved images. Code: `gateway/approved_set.py`. Tests: `tests/test_approved_set.py`.

## The store

The company's content system (a claims library, for example) publishes the set to an Azure Blob Storage container each time its data changes, whether from a scheduled sync or an urgent withdrawal:

```
<container>/current.json            the pointer, rewritten on every change and at least every minute
<container>/sets/<sha256>.json      each set, written once
```

`current.json`:

```json
{"sha256": "3c5e0f6d8a1b...", "data_version": "library-2026-12-31.4", "count": 214,
 "set": "sets/3c5e0f6d8a1b....json", "checked_at": "2026-12-31T07:42:10+00:00"}
```

`sets/<sha256>.json`:

```json
{
 "sha256": "3c5e0f6d8a1b...",
 "data_version": "library-2026-12-31.4",
 "blocks": [
  {"id": "PA-IND-01", "kind": "claim", "name": "the approved indication statement for Product A",
   "text": "Product A is approved for adults with moderate to severe plaque psoriasis who are candidates for systemic therapy."},
  {"id": "PA-ISI-01", "kind": "safety", "name": "the approved safety text for Product A",
   "text": "Important safety information: Product A can cause serious infections. ..."},
  {"id": "PA-STD-01", "kind": "template", "name": "an approved standard sentence",
   "text": "You are receiving this email because you asked Fernhill Pharma for information."}
 ],
 "withdrawn": [
  {"id": "PA-EFF-09", "name": "the Product A claim “Product A cleared plaques in 9 of…”",
   "text": "Product A cleared plaques in 9 of 10 patients within two weeks.",
   "since": "2026-12-31", "why": "withdrawn"}
 ]
}
```

- `kind`: `claim`, `safety` or `template`. A claim needs its safety text in the same email, as with the pack's blocks.
- `name`: optional, what the rep's notice and the reviewer read ("The approved safety text for Product A was changed.").
- `withdrawn`: optional. Claims whose approval has ended: `why` is `withdrawn`, `expired` or `retired`, and `since` the date the approval ended (empty when the content system doesn't know it). A text that is also in `blocks` is ignored.
- `sha256`: SHA-256 of the blocks in canonical JSON. Each block is reduced to `id`, `kind`, `text` and `name` (a missing name reads as `""`), in the order stored, keys sorted, no spaces, UTF-8. With a non-empty `withdrawn` list, the hashed value is `{"blocks": [...], "withdrawn": [...]}`, each withdrawn entry reduced to `id`, `text`, `name`, `since` and `why`. It is the set's version. Each set is written once under its sha256, so the sha256 in an audit record always leads back to the texts it stood for.
- `data_version`: the content system's own version, kept for the record.
- `checked_at`: when the publisher last compared the set with its data. It moves at least every minute even when nothing changed, so a stopped publisher shows.
- The publisher leaves out of `blocks` withdrawn, retired and expired text, and safety text that isn't in effect today, and lists the claims in `withdrawn`.

## What the gateway does

1. Reads the pointer and its set once at start, before it takes mail, signed in with its managed identity.
2. Every `APPROVED_SET_POLL_SECONDS` (30) it checks the version it holds: a conditional read of the pointer with its ETag. `304`: unchanged. `200`: a new pointer; only when its sha256 differs from the set the gateway has does it read that set, recompute the SHA-256 and swap it in. The texts travel only when they change.
3. Swaps in a new set whole, between checks. A check in progress keeps the set it started with.
4. Keeps the last good set when an answer fails, isn't JSON, has no blocks, or doesn't match its hash.
5. **Fails closed when the set can't be confirmed.** The set counts as current while the pointer's `checked_at` and the gateway's last answer from the store are both within `APPROVED_SET_MAX_AGE_SECONDS` (300). Otherwise, and before the first load, an email that matches an approved block, word for word or edited, gets `451`: Exchange keeps it and tries again. The match uses the last set, or the pack's `approved.json` before the first load. A stale set could still hold a claim the company has withdrawn, so such an email waits. An email with no approved text is checked as usual.
6. **Holds an email that carries withdrawn text.** A withdrawn claim in the email, word for word or edited, sends it to the pack's hold route. The reviewer reads "This claim was withdrawn on 31 December 2026: the Product A claim “Product A cleared plaques in 9 of…”". A sentence that is closer to an approved block than to any withdrawn one stays an edited-text finding.
7. Writes which set each check used into the audit record: `approved_blocks.set` with `sha256`, `data_version`, `checked_seconds_ago`, `reached_seconds_ago` and `fresh` ([audit-record.md](audit-record.md)). Without a store, `set` is `{"source": "pack", "sha256": <the pack's hash>}`.

## Settings

| Setting | Meaning |
| --- | --- |
| `APPROVED_SET_URL` | The pointer's URL, `https://<account>.blob.core.windows.net/<container>/current.json`. Unset: approved text comes from the pack |
| `APPROVED_SET_POLL_SECONDS` | Seconds between version checks, default 30 |
| `APPROVED_SET_MAX_AGE_SECONDS` | How long a set counts as current without a fresh `checked_at` and a fresh answer, default 300 |

In `infra/`: `approvedSetUrl`, `approvedSetStorageId` (the store's storage account) and `approvedSetContainer` (default `gateway-approved-set`). With them, the deployment gives the gateway's identity Storage Blob Data Reader on that container only, and a private endpoint to the account's blob service in the gateway's network, registered in its private DNS zone.

## Security

- The gateway reads with its managed identity: no key, no shared secret, and read access to one container.
- The store keeps public network access off; the gateway reaches it through a private endpoint, so the set doesn't cross the internet.
- The set holds approved promotional text only: no email, no customer and no rep data.
- Write access to the container belongs to the publisher alone. Anyone who can write there decides what the gateway treats as approved text, so give that role to the content system's identity and nobody else.

## Limits

- **Up to one version check late.** A withdrawal reaches the gateway at its next check after the publisher writes it, 30 s by default, plus however long the content system takes to publish.
- **Withdrawn text is held only when the set lists it.** A claim that leaves `blocks` without an entry in `withdrawn` is checked like any other text, and the decision model can send it. The pack's `approved.json` can carry a `withdrawn` list too.
- **A long outage of the publisher or the store delays email with approved text.** Exchange retries a `451` for up to 24 hours, then gives up and tells the sender.
- **No transition period.** When an approved text changes, the old wording stops passing when the new one is published. An email drafted with the old wording before the change is returned with the edited-text notice.
