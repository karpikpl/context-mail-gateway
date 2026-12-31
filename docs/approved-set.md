# Approved set: approved text from a service, with a version check

The gateway passes approved text word for word and returns an email whose approved text was changed. Where that text comes from:

| Source | When to use it | A withdrawn claim stops passing |
| --- | --- | --- |
| The pack's `approved.json` | Approved text changes rarely, and a pack rebuild is part of every change | When the rebuilt pack is deployed |
| An approved-set service (`APPROVED_SET_URL`) | The company withdraws or changes approved text at short notice, for example a claim pulled after a label update | At the gateway's next version check after the service drops it: within about 30 s of the service, by default |

With a service, the pack still supplies everything else: the questions, cut-offs, routes, notices and approved images. Code: `gateway/approved_set.py`. Tests: `tests/test_approved_set.py`.

## What the service answers

Every 30 s the gateway sends the version it holds, the set's SHA-256. The service answers "unchanged" (`304`, no body), or sends the new set when the version moved. The texts travel only when they change, and the service answers a version check from its cached set without rebuilding it.


```
GET <APPROVED_SET_URL>
X-Gateway-Key: <key>
If-None-Match: "<sha256 of the set the gateway has>"
```

`304` when the version is the same, or `200` with the new set:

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
 ]
}
```

- `kind`: `claim`, `safety` or `template`. A claim needs its safety text in the same email, as with the pack's blocks.
- `name`: optional, what the rep's notice and the reviewer read ("The approved safety text for Product A was changed.").
- `sha256`: SHA-256 of the blocks in canonical JSON. Each block is reduced to `id`, `kind`, `text` and `name` (a missing name reads as `""`), in the order served, keys sorted, no spaces, UTF-8. The gateway computes the same and refuses a set whose hash differs. It is also the set's version: compare on it, not on `data_version`, because a withdrawal doesn't always change a library's data version.
- The service leaves out withdrawn, retired and expired text, and safety text that is no longer in effect.

## What the gateway does

1. Loads the set once at start, before it takes mail. Then, every `APPROVED_SET_POLL_SECONDS` (30), sends the version it holds (`If-None-Match`): `304` confirms it, `200` brings the new set.
2. Swaps in a new set whole, between checks. A check in progress keeps the set it started with.
3. Keeps the last good set when an answer fails, is not JSON, has no blocks, or doesn't match its hash. The log says why, never the key.
4. **Fails closed when the set can't be confirmed.** When no answer has confirmed the set for `APPROVED_SET_MAX_AGE_SECONDS` (300), or before the first load, an email that matches an approved block, word for word or edited, gets `451`: Exchange keeps it and tries again. The match uses the last set, or the pack's `approved.json` before the first load. A stale set could still hold a claim the company has withdrawn, so such an email waits. An email with no approved text is checked as usual.
5. Writes which set each check used into the audit record: `approved_blocks.set` with `sha256`, `data_version`, `confirmed_seconds_ago` and `fresh` ([audit-record.md](audit-record.md)). Without a service, `set` is `{"source": "pack", "sha256": <the pack's hash>}`.

## Settings

| Setting | Meaning |
| --- | --- |
| `APPROVED_SET_URL` | The service's HTTPS URL. Unset: approved text comes from the pack |
| `APPROVED_SET_KEY_SECRET_URI` | Key Vault secret holding the key, read with the gateway's managed identity and cached for `APPROVED_SET_KEY_TTL` (300 s), so a rotated key is picked up without a restart. `infra/` sets it to the gateway vault's `cmg-approved-set-key` when `approvedSetUrl` is set |
| `APPROVED_SET_KEY` | The key itself, for local tests only |
| `APPROVED_SET_POLL_SECONDS` | Seconds between version checks, default 30 |
| `APPROVED_SET_MAX_AGE_SECONDS` | How long a set counts as current without a confirming answer, default 300 |

## Security

- The set holds approved promotional text only: no email, no customer and no rep data. It is still the company's own content, so the service asks for a key and the gateway sends it only over HTTPS.
- Reach: the reference deployment calls the service over the internet, from the gateway's fixed egress IP, and the service accepts that IP only. **For production, use private networking instead**: VNet peering between the gateway's network and the service's, or a private endpoint for the service in the gateway's network, so the set never crosses the internet.
- The key lives in the gateway's Key Vault (public network access off, read through the private endpoint) and in the service's own secret store. Rotate it in both.

## Limits

- **Up to one version check late.** A withdrawal reaches the gateway at its next version check after the service has it, 30 s by default, plus however long the service itself takes to see it.
- **A long outage of the service delays email with approved text.** Exchange retries a `451` for up to 24 hours, then gives up and tells the sender.
- **No transition period.** When an approved text changes, the old wording stops passing when the new one starts. An email drafted with the old wording before the change is returned with the edited-text notice.
