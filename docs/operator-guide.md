# Operator guide: deploy, configure, identities, reset

One page for the person who runs the gateway. It links to the detailed pages rather than repeating them.

Related pages: [user guide](user-guide.md), [sample scenarios](scenarios.md), [exchange-setup.md](exchange-setup.md), [exchange-handoff.md](exchange-handoff.md), [high-availability.md](high-availability.md), [infra/README.md](../infra/README.md).

## Order of work

1. **Certificate.** A public CA certificate for `<gateway-host>`, a name that is an accepted domain in the tenant, stored as a Key Vault secret. Exchange validates it on the way out and identifies the gateway by it on the way back.
2. **Deploy** with `azd up` (prerequisites and commands in the [README](../README.md#deploy-with-azd)). Collect `GATEWAY_FQDN` and `GATEWAY_EGRESS_IP`; point `<gateway-host>` at the FQDN with a CNAME.
3. **Check the egress IP's reputation** before Exchange sees it. A new cloud IP can already be on a blocklist; Exchange refuses mail from a listed IP on the return leg unless it recognises the gateway by its inbound connector. `infra/check-deployment.sh` looks the IP up on Spamhaus ZEN and checks the app, the NAT IP, DNS and the tenant setting; it only reads.
4. **Exchange** (an Exchange admin): accepted domain, outbound connector with domain validation, certificate-based inbound connector, the transport rule with `-RuleErrorAction Defer` and the egress IP as its only exception. Scripts with placeholders: `infra/exchange/`.
5. **Smoke test** from inside the gateway's environment (`eval/azure_smoke.py` as a Container Apps job), then one real message from a test mailbox.
6. **Tighten:** `EXO_CLIENT_CERT=require` once the log shows Exchange's client certificate as valid.

## Settings

| Group | Settings | Notes |
| --- | --- | --- |
| Check | `PACK` (`pharma`, `finance`, a folder, or a private pack image `oci://<registry>/<repository>@sha256:...`, read with the gateway's AcrPull: [checker/packsource.py](../checker/packsource.py)), `MODEL` (`decision` or `foundry`, `chat`, `mock`), `FOUNDRY_ENDPOINT`, `DECISION_DEPLOYMENT`, `MODEL_TIMEOUT`, `CHECK_TIMEOUT`, `CHUNK_CHARS`, `DEFENCES` | Wording and cut-offs live in the pack and are frozen together |
| Who may connect | `ALLOWED_TENANT_ID`, `EXO_CLIENT_CERT` (`log` or `require`), the ingress allow-list `allowedSmtpSourceRanges` | Three checks, outermost first ([exchange-setup.md](exchange-setup.md#who-can-connect-to-the-gateway)) |
| TLS | `TLS_CERT_SECRET_URI` (or `TLS_CERT`, `TLS_KEY`, `TLS_CERT_PEM`), `GATEWAY_HOSTNAME`, `CERT_CHECK_SECONDS`, `TLS_MODE` | A new secret version is picked up within 5 minutes. `TLS_MODE=require` (the default): without a certificate it could load, the gateway does not start, so it never accepts mail without STARTTLS; Exchange keeps the mail queued meanwhile. `TLS_MODE=off` allows plain SMTP when no certificate is configured, for local tests only |
| Delivery | `DELIVERY`, `RELAY_HOST`, `RELAY_PORT`, `RELAY_STARTTLS`, `RELAY_TRANSPORT` (`smtp` or `graph`), `APPROVED_TOKEN_SECRET_URI`, `APPROVED_TOKEN_TTL` | `graph` is a stopgap while the relay IP has no reputation |
| Holds | `HOLD_STORE`, `HOLD_BLOB_URL`, `HOLD_TABLE_URL`, `HOLD_DIR` | Written before the gateway answers `250` |
| Approved text from a versioned store | `APPROVED_SET_URL`, `APPROVED_SET_POLL_SECONDS`, `APPROVED_SET_MAX_AGE_SECONDS` | Optional. Approved text comes from a Blob Storage container the company's content system publishes to; every 30 s the gateway checks the version it holds with its managed identity and reads a new set only when it moved; while it can't be confirmed, email with approved text gets `451` ([approved-set.md](approved-set.md)) |
| Audit record | `AUDIT_STORE`, `AUDIT_CONTAINER`, `AUDIT_BLOB_URL`, `AUDIT_DIR` | One record per checked email, written before the email is sent, returned or held; no record means `451`. Container `audit` with a retention policy: [audit-record.md](audit-record.md) |
| Telemetry | `APPLICATIONINSIGHTS_CONNECTION_STRING`, `TELEMETRY` (`off` turns it off), `TELEMETRY_SAMPLING` (default `1.0`), `TELEMETRY_METRIC_SECONDS` (default `60`), `OTEL_SERVICE_NAME` | On when the connection string is set; Bicep sets it on both apps from the Application Insights resource it creates. Traces, metrics and logs with OpenTelemetry: one trace per email with a span per step, a span per officer API request, twelve metrics and the log lines with their trace ([observability.md](observability.md)). Nothing from an email, and no address, leaves the process. Ingestion with the apps' identity (Monitoring Metrics Publisher on the resource); local authentication is off |
| Officer API | `OFFICER_API_TENANT_ID`, `OFFICER_API_AUDIENCE`, `OFFICER_API_ROLE`, `OFFICER_API_SCOPE`, `OFFICER_API_PORT`, `OFFICER_API_AUTH` | Set by Bicep when `OFFICER_API_CLIENT_ID` is in the azd environment |
| Notices | `RETURN_MODE` (`notice` or `ndr`), `NOTICE_FROM`, `NOTICE_TRANSPORT` (`smtp` or `graph`), `NOTICE_MAILBOX`, `NOTICE_POLL_SECONDS`, `NOTICE_PROBE_SECONDS` | Graph recommended until the relay IP is recognised |
| Log retention and tag (azd settings) | `LOG_RETENTION_DAYS` (default `30`, up to `730`), `WORKLOAD_TAG` (default empty) | How long the Log Analytics workspace keeps the gateway's logs, and an optional `workload` tag on the resource group and every resource, for an inventory or a cost report. Set both before `azd provision` if the deployed values differ from the defaults, or the provision puts the defaults back |
| Alerts and budget (azd settings, off unless `ALERT_EMAIL` is set) | `ALERT_EMAIL`, `ALERT_FREQUENCY` (`PT15M` or `PT5M`), `BUDGET_USD` | Three alerts, by email: the gateway answered `451` for an email (any cause; the alert lists the cause and the check ID), an audit record wasn't written (gateway or officer API), the decision model's deployment answered `429`. The first two are log queries on `ContainerAppConsoleLogs` over 15 minutes ([infra/modules/alerts.bicep](../infra/modules/alerts.bicep)); about USD 0.50 a month each at `PT15M`, 1.50 at `PT5M`, list prices. `BUDGET_USD` adds a monthly budget on the resource group with notices at 80% spent and 100% forecast. There is no alert on the age of held mail |

## Identities and permissions

| Who | Permission | Why |
| --- | --- | --- |
| Gateway user-assigned identity | AcrPull; read on the one certificate secret (through a private endpoint); Blob and Table data roles on the hold store; Cognitive Services User on the Foundry resource | Image, certificate, holds and notices, the decision model. No keys anywhere |
| Same, only with `NOTICE_TRANSPORT=graph` | `Application Mail.Send`, scoped with Exchange RBAC for Applications to the one notice mailbox | Never a tenant-wide Graph grant. [Setup](exchange-setup.md#return-notices-over-the-relay-or-graph-with-mailsend-for-one-mailbox) |
| Same, only with `RELAY_TRANSPORT=graph` | `Mail.Send` scoped to the field group; a header exception on the rule for `X-CMG-Approved`, whose value is a Key Vault secret to rotate | [Setup](exchange-setup.md#approved-mail-over-graph-relay_transportgraph) |
| Exchange admin | Creates the connectors and the rule | `azd` never touches Exchange |
| Reviewers | The app role `Holds.Review` on the officer API's app registration (`infra/officer-app.sh --assign-group <reviewers>`), used through a review screen; or the admin command as a job in the gateway's environment | The hold store is reachable only from the gateway's VNet. The API records the reviewer from their Entra token ([officer-api.md](officer-api.md)) |
| Review screen (for example a CRM) | Delegated permission to scope `Holds.Access` of the officer API, with admin consent | Asks for a token for the signed-in reviewer |
| Senders whose CRM registers drafts | The app role `Drafts.Register` (`infra/officer-app.sh --assign-drafts-group <group>`), through the CRM on their behalf; `DRAFT_REGISTRATION=on` in the azd environment | The officer API runs the same check as the gateway, with the same model and pack, as its own managed identity (`id-cmg-officer`) ([draft-registration.md](draft-registration.md)) |

## Day-to-day

- **Holds:** through a review screen on the [officer API](officer-api.md) (`OFFICER_API_URL`), or `python gateway/admin.py list`, `release <id> <officer>`, `reject <id> <officer>`, `reveal <id> <officer> <reason>`. Release refuses to run without `DELIVERY`. [How to run it as a job](exchange-handoff.md#holds-list-release-reject-reveal).
- **Logs:** paths, verdicts, rule IDs and timings; never email text. Query `ContainerAppConsoleLogs` in the Log Analytics workspace.
- **Certificate renewal:** put a new version in the same secret; the gateway restarts itself to load it.
- **Exchange ranges:** refresh the ingress allow-list with `infra/exo-smtp-ranges.sh`.
- **Scale down and up:** [exchange-handoff.md](exchange-handoff.md#scale-down-after-the-tests-scale-up-for-the-demo).

- **Which code is running:** the first log line of the gateway and of the officer API is `build <commit>`, the git commit the image was built from; `+local` after it means the build had uncommitted changes. `azd up`, `azd package` and `azd deploy` each set it before the image is built (two hooks in `azure.yaml`); an image built another way says `unknown` unless `--build-arg GIT_COMMIT=...` is passed.

## Failure behaviour

| What fails | What the gateway answers | What happens to the mail |
| --- | --- | --- |
| The model or the check | `451` | Exchange keeps the message queued and retries for up to 24 hours. Nothing goes out unchecked |
| The hold or notice store | `451` | The same |
| The return leg (Exchange refuses the relay) | `451` | The same. A permanent refusal for some recipients also gives `451` for all; a bad recipient is retried until Exchange gives up |
| The transport rule can't be processed | (Exchange) | `-RuleErrorAction Defer` keeps the message instead of sending it unrouted |
| A notice can't be sent | (worker) | Retried with back-off up to an hour apart; marked `failed` after 24 hours and logged for an operator |
| Telemetry export | (no change) | A failed export or a bad telemetry setting is logged and dropped; it never changes a route or delays an email |

## Reset and remove

| What | How |
| --- | --- |
| Exchange routing | `infra/exchange/remove-all.ps1`: the rule first, so no mail is routed to a connector that is about to go, then the connectors and the notice mailbox's scoped permission (the mailbox itself is kept) |
| Held mail | Release or reject each hold before removing storage |
| Everything in Azure | Remove the delete lock on the storage account first (`az lock delete --name keep-held-mail-and-audit --resource-group <resource-group> --resource-type Microsoft.Storage/storageAccounts --resource <storage-account>`), then `azd down --purge`. A deleted blob or container stays restorable for 30 days. For a throwaway deployment, `azd env set STORAGE_DELETE_LOCK false` before `azd up` leaves the lock out |

## Known limits

The [README's limits](../README.md#limits) apply: a reference, not a product; one region and one replica in the deployed reference; no officer UI; partial delivery isn't handled; redaction is pattern based; sending on port 25 from Container Apps worked in tests but Microsoft calls it unsupported.
