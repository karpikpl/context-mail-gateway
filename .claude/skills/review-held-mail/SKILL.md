---
name: review-held-mail
description: "List, read, release or return held email through the context-mail-gateway officer API, and read the audit trail of a decision. Use when asked to act on holds, work a review queue, release or return a held email, or script a review screen against the API."
---

# Review held mail through the officer API

Contract: `docs/officer-api.md`. Code: `gateway/officer.py`. Releasing sends real email to real recipients in a deployed gateway, so a release or a return is done only when a person asked for that specific hold.

## Set up the call

Local (after the skill `run-gateway-locally`): `BASE=http://localhost:8080` and `AUTH="Accept: application/json"`. No token is needed, because `OFFICER_API_AUTH=off` gives a fixed local reviewer.

Deployed: `BASE=$(azd env get-value OFFICER_API_URL)`, and every call but `/healthz` needs an Entra access token for the API's app registration, with the app role `Holds.Review` (and the scope `Holds.Access` for a signed-in user):

```bash
TOKEN=$(az account get-access-token --resource "api://<officer-api-client-id>" --query accessToken -o tsv)
AUTH="Authorization: Bearer $TOKEN"
```

## Steps

1. Health, then the queue.

   ```bash
   curl -s $BASE/healthz
   curl -s -H "$AUTH" "$BASE/api/holds"                      # pending; add ?status=all&limit=100 for history
   ```

2. Read one hold. `redacted_text` is the email as the recipient reads it with names after a title, addresses, phone numbers and IDs as tokens. `reasons` are in plain words: `title`, `why`, `fix`, and `detail` with the scores.

   ```bash
   curl -s -H "$AUTH" "$BASE/api/holds/<hold-id>"
   ```

3. Decide. Release sends the stored original to its recipients. Return sends the sender a notice with every finding and your reason; a reason is required.

   ```bash
   curl -s -X POST -H "$AUTH" -H "Content-Type: application/json" \
        -d '{"note": "Approved speaker programme"}' "$BASE/api/holds/<hold-id>/release"

   curl -s -X POST -H "$AUTH" -H "Content-Type: application/json" \
        -d '{"reason": "Please remove the dinner offer"}' "$BASE/api/holds/<hold-id>/return"
   ```

   An appeal (`"route": "appeal"`) is a returned email its rep asked about: read `appeal.question` and `appeal.returned` with the reasons. Release sends it as it was returned; `confirm-return` keeps it returned and sends the rep your answer as the reason.

   ```bash
   curl -s -X POST -H "$AUTH" -H "Content-Type: application/json" \
        -d '{"reason": "The comparison is not in the label; use the approved claim"}' "$BASE/api/holds/<hold-id>/confirm-return"
   ```

4. Read the trail for the email: the gateway's `checked` record, then the reviewer's (and for an appeal, the rep's `appealed` before it).

   ```bash
   curl -s -H "$AUTH" --get "$BASE/api/audit" --data-urlencode "message_id=<message_id from the hold>"
   ```

## Check success

- A decision answers `200` with `"status": "released"` or `"returned"`, a `decision` object naming who decided, and `"audit": {"written": true}`.
- `GET /api/holds` does not list the hold.
- The audit call returns two records for the email: `checked`, then `released` or `returned`.

## What the errors mean

| Status | Meaning | What to do |
| --- | --- | --- |
| `401`, `403` | No token, wrong tenant or audience, or the role or scope is missing | Fix the token; don't retry blindly |
| `404` | No such hold | Check the ID |
| `409 already_decided` | Someone decided it first; the body shows the current state | Stop. Never try again |
| `502 delivery_failed` | Exchange didn't take the release; the hold is pending again | Tell the person; retry later |
| `400 reason_required` | A return needs a reason of 1 to 1,000 characters | Add it |
| `503 store_unavailable` | Storage or the notice store isn't reachable | Retry later |

## Never

- Never release or return a hold nobody asked you to decide, and never decide in bulk.
- Never look for a way to read the original message. The API doesn't return it. Showing the original is a separate, logged action for a person (`python gateway/admin.py reveal <hold-id> <officer> <reason>`).
- Never put `officer` in the body to act as someone else. The decision maker comes from the token; a named officer is stored as not authenticated.
- Never run with `OFFICER_API_AUTH=off` against the Azure hold store. The API refuses to start that way.
- Never copy a hold's sender, recipients or text into logs, tickets or commits.
