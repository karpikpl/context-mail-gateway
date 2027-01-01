# Draft registration

A CRM that writes email for its users can have each draft checked before the user sends it. The check runs once, on the whole draft, and the user sees its result in the CRM. On transport the gateway recognises the registered email and sends it without asking the model again; it judges only what a person added or changed after registration.

Off by default (`DRAFT_STORE=off`): every email is then checked whole, with or without a reference line.

## The flow

1. The CRM builds the message it is about to send and posts it to the officer API, as the signed-in sender (on-behalf-of):

   ```
   POST /api/drafts   {"draft_id": "DR-1042", "mime": "<base64 of the RFC 5322 message>"}
   ```

2. The officer API runs the gateway's check on the whole draft: the same pack, the same questions, the quoted thread as context, the same code checks. It writes a `registered` audit record.
3. Route `send`: it stores a registration and answers `201` with a reference:

   ```json
   {"check_id": "…", "draft_id": "DR-1042", "outcome": "send", "route": "send", "findings": [], "flags": [],
    "ref": "D-7K2Q9XHM4P3A", "footer_line": "Ref D-7K2Q9XHM4P3A", "expires": "2027-01-15T10:02:11Z"}
   ```

   Any other route: `200` with the findings the sender's notice would give (what was flagged, why, what to change; no change while held) and no reference. Nothing is stored. The CRM shows the findings and does not send.
4. The CRM puts `footer_line` in the email's footer, visible, and sends as usual. Exchange routes it to the gateway like any other email.
5. The gateway finds the reference in the visible text, takes that line out, and compares the email with the registration.

## What the gateway does with a reference

| The email, compared with its registration | What the gateway does | Audit |
| --- | --- | --- |
| Same content, same sender, a registered recipient, same pack, not expired | Runs the code checks again (approved text word for word, withdrawn claims, one medicine per email, required safety text, stage 0 rules and signals) and uses the registered model answers. No model call. A claim withdrawn since registration still holds the email | `registered_send`, `registration.match: unchanged` |
| Same sender, recipients and pack; every registered sentence still there and at least one added | The model judges the added sentences as `rep_own_words`, with the registered rest as `context_checked_text`, context only. The code checks run on the whole email | `checked`, `match: added` |
| Same sender, recipients and pack; at least one sentence changed (a new sentence in place of a registered one, the subject included) and at least half of the registered sentences still there | As above: the new sentences are `rep_own_words`, the registered rest `context_checked_text` | `checked`, `match: edited` |
| Same sender, recipients and pack; anything else changed (a sentence removed or edited, the order, the subject, a link, a file, an image) | The whole email is judged, as if it had no reference | `checked`, `match: changed` |
| No registration, expired, another sender, a recipient not registered, another pack, or the store can't be read | The whole email is judged | `checked`, `match`: `not_found`, `expired`, `other_sender`, `other_recipient`, `other_pack`, `store_unavailable` or `not_configured` |

A reference never sends an email on its own. Every path runs the code checks, and every path but `unchanged` asks the model. If the model can't be reached on a path that needs it, the gateway answers `451`, as for any email.

## What counts as the same content

The fingerprint is a SHA-256 over what the check reads: the subject, the visible text, hidden text, each attachment and inline image by SHA-256, remote image URLs and link targets. Whitespace is collapsed and Unicode is NFKC-normalised first, so a different transfer encoding or line wrapping on the way through Exchange is the same content; a changed word, link, image or file is not. The reference line itself is taken out before the fingerprint and before the check, so the check reads the email as it was registered. An email with two different references gets the whole check.

Added sentences are found by sentence hashes of the sender's own words (quoted messages apart), salted per registration. Removing a sentence can change what the rest means, so any removal means the whole check.

## What a registration keeps

No email text and no addresses:

| Field | What |
| --- | --- |
| `ref`, `check_id`, `created`, `expires` | The reference, the registration check's ID (also in its `registered` audit record) and the validity window, `DRAFT_TTL_DAYS` (14) |
| `draft_id_sha256` | SHA-256 of the CRM's draft ID |
| `sender_sha256`, `recipients_sha256` | SHA-256 of the sender's address and of each To, Cc and Bcc address |
| `fingerprint`, `salt`, `sentences` | The content fingerprint and the salted sentence hashes |
| `pack` | The pack's content hash, registry digest and question-set hash. A new pack makes every earlier registration count for nothing |
| `answers`, `model` | The model's scores for each question, and the model that gave them |

Stores: an Azure blob container `drafts` in the hold store's account, one JSON blob per reference, written once; a lifecycle rule deletes it a day after it expires (`infra/modules/gateway.bicep`, `draftRegistration=on`). A folder (`DRAFT_STORE=file`) or memory for local runs.

## Who may register

`POST /api/drafts` needs the app role `Drafts.Register` in a delegated token (scope `Holds.Access`), so the CRM calls it on behalf of the signed-in sender. The draft's `From` must be the token's `preferred_username` or `email`; an app-only token is refused. `infra/officer-app.sh --assign-drafts-group <group>` adds the role and assigns it. With `OFFICER_API_AUTH=off` (local only) the draft's `From` is taken as the sender.

| Status | When |
| --- | --- |
| `201` | Registered. `ref`, `footer_line`, `expires` |
| `200` | Checked, not sendable: `outcome` `return` or `hold`, `findings`, no reference |
| `400 bad_request` | No `draft_id` (1 to 100 characters), `mime` not base64, larger than `DRAFT_MAX_BYTES` (4 MiB), no single `From` or no recipient |
| `401`, `403` | No valid token, no `Drafts.Register`, an app-only token, or a `From` that isn't the caller |
| `503 check_unavailable` | The model could not be reached. Nothing is stored; the CRM sends without a reference and the gateway checks the email whole |
| `503 store_unavailable` | Checked but not stored, or the audit record not written. As above |
| `503 not_configured` | `DRAFT_STORE=off` |

## Settings

Both the gateway and the officer API read these; the officer API also needs the gateway's model, pack and approved-set settings, because it runs the same check.

| Variable | Default | Effect |
| --- | --- | --- |
| `DRAFT_STORE` | `off` | `off`, `azure`, `file` or `memory` (one process only: tests) |
| `DRAFT_BLOB_URL`, `DRAFT_CONTAINER` | `HOLD_BLOB_URL`, `drafts` | The blob endpoint and container for `azure` |
| `DRAFT_DIR` | `drafts` | Folder for `file` |
| `DRAFT_TTL_DAYS` | `14` | How long a registration is valid |
| `DRAFT_MAX_BYTES` | `4194304` | Largest message `POST /api/drafts` accepts |
| `OFFICER_API_DRAFTS_ROLE` | `Drafts.Register` | The app role a sender needs to register a draft |

## Limits

- **The added- and changed-sentence modes are not measured.** The model reads the added sentences with the rest as `context_checked_text`, a field the packs' questions were not tuned with. The evaluation sets measure whole emails only. Until it is measured, treat `match: added` and `match: edited` results as a whole-email check would be treated.
- **Mail written outside the CRM.** Outlook rewrites HTML when a user edits a draft (styles, spacing, wrapping, sometimes links), so a registered email edited in Outlook is unlikely to keep its fingerprint; it is then judged whole, which is safe but costs a model call. Outlook on a phone and Copilot drafts are not registered at all.
- **A signed body hash breaks.** A CRM that signs the email body before registration changes the body when it adds the reference line; sign after adding it, or leave the line out of the signed part.
- **Short sentences can be guessed from their hash** by someone who reads the store and knows the salt. The store is private to the gateway's identity.
