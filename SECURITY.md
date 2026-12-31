# Security

This repository is a reference implementation, not a supported product. It is offered as is, under the Apache-2.0 licence. Review it against your own requirements before you put real email through it.

## Report a problem

Please do not open a public issue for a security problem. Use GitHub's private reporting instead: the repository's **Security** tab, then **Report a vulnerability**. Say what you found, how to reproduce it, and what it would let someone do.

Fixes land on `main`. There are no maintained release branches.

## What the design defends against

| Risk | Control | Where |
| --- | --- | --- |
| Email going out unchecked when something breaks | Any failure in the check, the hold store or the relay answers `451`; Exchange keeps the message and retries. The transport rule itself fails closed (`-RuleErrorAction Defer`). Without a TLS certificate it could load, the gateway does not start (`TLS_MODE=require`, the default), so it never accepts mail without STARTTLS | `gateway/server.py`, `tests/test_fail_closed.py`, `tests/test_tls_start.py`, `tests/test_gateway.py`, `infra/exchange/3-transport-rule.ps1` |
| Someone else using the gateway as a relay | The gateway relays to one fixed host only (`RELAY_HOST`), never to an address taken from the message. Who may connect is limited three ways: an ingress allow-list of Exchange Online's published ranges, the tenant header (`ALLOWED_TENANT_ID`), and Exchange Online's client certificate (`EXO_CLIENT_CERT=require`) | `infra/main.bicep`, `gateway/server.py`, `gateway/exo_cert.py`, `tests/test_exo_cert.py` |
| A sender skipping the check with a forged header | The routing rule's only exception is the gateway's fixed egress IP. An incoming copy of the gateway's audit header is dropped | `gateway/loopguard.py`, `tests/test_loopguard.py` |
| Text written to steer the model, or hidden from the check | Hidden text, encodings, unreadable files and images, and text addressed to a model are held for a person without a model call. The model returns probabilities only; code picks the route | `checker/check.py`, `checker/routing.py`, `tests/test_defences.py`, [docs/adversarial.md](docs/adversarial.md) |
| Unauthorised release of held email | Every officer API call except `/healthz` needs an Entra access token: RS256 signature from the tenant's keys, issuer, audience, expiry, the app role, and for a signed-in user the scope. The decision maker is taken from the token. Running without authentication is refused with the Azure hold store | `gateway/officer.py`, `tests/test_officer.py`, [docs/officer-api.md](docs/officer-api.md) |
| Personal data reaching the model or the logs | Names after a title, email addresses, phone numbers and ten-digit identifiers are replaced by tokens before the model call. Other names are not replaced: the model doesn't need them to decide, and no rule we know of requires removing them. `python -m checker.show_model_input <file.eml>` prints the model's input for any email. Check records and logs keep IDs, routes and scores, not email text. A reviewer sees the redacted text; showing the original is a separate, logged action | `checker/redact.py`, `checker/show_model_input.py`, `gateway/holds.py`, `tests/test_redaction.py`, `tests/test_check.py` |
| Stored secrets | None in the repository or the app settings. A managed identity reads the certificate from Key Vault, writes held mail to storage and calls the model. Key Vault and storage have public network access off and are reached over private endpoints; storage has shared-key access off | `infra/modules/gateway.bicep` |
| A tampered private pack | A pack pulled from a registry is checked against its digest, and archive members that would unpack outside the pack folder are skipped | `checker/packsource.py`, `tests/test_packsource.py` |
| A decision that can't be traced, or a record changed afterwards | Every checked email gets an audit record before it is sent, returned or held (no record: `451`), and every reviewer decision gets one too. The records hold the pack and question-set hashes, the model, every score and cut-off, and who decided, but no email text and no full addresses. They sit in a blob container with a time-based retention policy, so they can't be changed or deleted while it holds | `gateway/audit.py`, `tests/test_audit.py`, [docs/audit-record.md](docs/audit-record.md) |
| A withdrawn claim passing as approved text, or passing at all | With a versioned store, every 30 s the gateway checks the version of the approved set it holds and reads a new set only when it moved; it checks the set's SHA-256 and keeps the last good set on a bad answer. When the set can't be confirmed for 5 minutes, email with approved text gets `451` instead of passing on a stale set. A claim the set lists as withdrawn, expired or retired holds the email for a person, word for word or edited. It reads with its managed identity, through a private endpoint, from one container | `gateway/approved_set.py`, `checker/approved.py`, `tests/test_approved_set.py`, `tests/test_withdrawn.py`, [docs/approved-set.md](docs/approved-set.md) |
| A compromised container | The image runs as a non-root user and listens on an unprivileged port | `Dockerfile` |

## Known limits

These are stated in the README and repeated here so a reviewer finds them in one place.

- **Redaction is pattern based.** Names after a title, email addresses, phone numbers and ten-digit IDs are replaced, for the model and for the reviewer. Other names are not replaced: the model doesn't need them to decide, and no rule we know of requires removing them. Identifiers in other formats get through.
- **The tenant header alone is not proof.** Anyone who can connect can write `X-MS-Exchange-CrossTenant-Id`. It keeps other tenants out only together with the ingress allow-list and the client certificate check. `EXO_CLIENT_CERT` starts as `log`; switch it to `require` once the log shows Exchange's certificate as valid.
- **`ALLOWED_TENANT_ID` is optional.** Without it the gateway checks and relays mail from any tenant that can connect, and says so in a warning at start. Set it in every deployment.
- **The audit container's retention policy is created unlocked.** It blocks changes and deletes, but an account owner can shorten or remove it. Lock it for regulatory retention once tested; locking can't be undone ([docs/audit-record.md](docs/audit-record.md#where-it-is-kept)).
- **Whoever can write the approved set's container decides what counts as approved text.** Give write access to the publishing system's identity only ([docs/approved-set.md](docs/approved-set.md#security)).
- **The officer API has no network restriction of its own.** It is an external HTTPS endpoint protected by Entra tokens. Put it behind your own network controls if your policy asks for that.
- **Logs name the reviewer.** Officer decisions are logged with the signed-in user's name, because a decision record needs it. Treat the Log Analytics workspace as holding personal data.
- **The Graph relay uses a shared secret header.** With `RELAY_TRANSPORT=graph`, approved mail carries a header whose value is a Key Vault secret. Rotate it, and switch back to `smtp` when the certificate connector is enabled.
- **Dependencies** are pinned with hashes in `uv.lock`; the container base images are pinned by tag, not by digest. Dependabot proposes updates for both and for the GitHub Actions.
- **The model is a hosted service.** Check its data handling and abuse-monitoring terms before sending it real email, even redacted.

All data in this repository is invented. Do not add real email, real names or tenant identifiers to issues, pull requests or test data.
