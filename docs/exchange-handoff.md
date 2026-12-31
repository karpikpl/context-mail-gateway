# Handoff to the Exchange side: the deployed gateway

What a test deployment made with `azd up` hands to the Exchange administrator, and what it checked on its own. The values below are placeholders: get yours with `azd env get-values`. The Exchange connectors and rules are set by the Exchange administrator, never from this repo.

## Values

| What | Value |
| --- | --- |
| Gateway's Azure name | `GATEWAY_FQDN`, port 25 |
| Smart host (outbound connector) | `<gateway-host>`: the name on the certificate below, an accepted domain in the tenant. A CNAME from `<gateway-host>` to the Azure name is needed before Exchange connects |
| **NAT egress IP** (loop guard and inbound connector) | `GATEWAY_EGRESS_IP` |
| Certificate | A public CA certificate for `<gateway-host>` in your own Key Vault (PEM or PKCS#12 secret), read through a private endpoint in the gateway's VNet. The gateway's identity has Key Vault Secrets User on that one secret |
| Return leg | The gateway relays checked mail and SMTP notices to the tenant's MX host (`RELAY_HOST` in the azd environment) on 25, with STARTTLS, presenting the same certificate. Needs an inbound connector Exchange recognises; without one Exchange refuses the Azure IP (`550 5.7.1 ... blocked using Spamhaus` in the test tenant). Until then, `RELAY_TRANSPORT=graph` submits approved mail through Graph as the sender instead ([exchange-setup.md](exchange-setup.md#approved-mail-over-graph-relay_transportgraph)) |
| Ingress allow-list | `allowedSmtpSourceRanges`: Exchange Online's published SMTP ranges `40.92.0.0/15`, `40.107.0.0/16`, `52.100.0.0/14`, `104.47.0.0/17`, kept by `azd provision`. A client outside them gets the banner, then is cut off at its first command ([below](#who-can-connect)) |
| Exchange client certificate | `EXO_CLIENT_CERT=require`: the gateway asks for the client's certificate during STARTTLS, validates it and refuses every later command with `554` unless it is Exchange Online's. Each result is logged (`starttls {...}`) ([below](#who-can-connect)) |
| Tenant check | On. The gateway answers `550 5.7.1 Not accepted for this organisation` to mail without the tenant's `X-MS-Exchange-CrossTenant-Id` |
| Pack | `pharma` (Fernhill Pharma). Switch with `azd env set PACK finance` and `azd provision` |
| Held mail | Blob `holds/<id>.eml` and table `holds` in the gateway's storage account, private endpoint only |
| Returned mail | `RETURN_MODE=notice`: the original and a pending notice in the same container (`notices/<id>.eml`) and table (partition `notice`); the rep gets a branded notice from `NOTICE_FROM`, sent with Graph `sendMail` as that mailbox (`NOTICE_TRANSPORT=graph`, `Mail.Send` scoped to that mailbox). Over the relay, Exchange refused the egress IP (Spamhaus) |
| Gateway identity, for Exchange | `GATEWAY_IDENTITY_CLIENT_ID` (application ID) and `GATEWAY_IDENTITY_PRINCIPAL_ID` (service principal object ID) |

## What to set in Exchange

The documented add-on pattern ([Learn, integrate an email add-on service](https://learn.microsoft.com/exchange/mail-flow-best-practices/use-connectors-to-configure-mail-flow/integrate-office-365-with-an-email-add-on-service)); reasons in [exchange-setup.md](exchange-setup.md).

| Piece | Setting |
| --- | --- |
| DNS | CNAME `<gateway-host>` to the gateway's Azure name |
| Accepted domain | `<gateway-host>` (must be an accepted domain in the tenant) |
| Outbound connector | `-SmartHosts <gateway-host> -TlsSettings DomainValidation -TlsDomain <gateway-host> -IsTransportRuleScoped $true -UseMxRecord $false` |
| Transport rule | `-RouteMessageOutboundConnector <connector>`, `-ExceptIfSenderIpRanges <GATEWAY_EGRESS_IP>` (the loop guard), **`-RuleErrorAction Defer`**, `-StopRuleProcessing $true`, scoped to the test mailbox or group |
| Inbound connector (return leg) | `-ConnectorType OnPremises -SenderDomains * -RequireTls $true -RestrictDomainsToCertificate $true -TlsSenderCertificateName <gateway-host>`. **No `-SenderIPAddresses`**: Microsoft's inbound connector FAQ allows only a unique certificate domain for this scenario. The connector may be created disabled; enabling it can need Microsoft Support with a business justification (same FAQ) |
| Graph relay, only for `RELAY_TRANSPORT=graph` | `Application Mail.Send` for the gateway identity scoped to `<field-group>` with Exchange RBAC for Applications; on the transport rule, a second exception: header `X-CMG-Approved` matches `^<token>$`, the value of the secret `cmg-approved-token` in the gateway's Key Vault; recommended, a later rule that removes that header. Rotate the token ([exchange-setup.md](exchange-setup.md#approved-mail-over-graph-relay_transportgraph)) |
| Notice mailbox, only for `NOTICE_TRANSPORT=graph` | A shared mailbox `<notice-mailbox>`; `New-ServicePrincipal` for the gateway identity; `New-ManagementScope` holding only that mailbox; `New-ManagementRoleAssignment -Role "Application Mail.Send" -App <client-id> -CustomResourceScope <scope>`. No Graph permission in Entra ID ([commands](exchange-setup.md#return-notices-over-the-relay-or-graph-with-mailsend-for-one-mailbox)) |

Scripts with placeholders: `infra/exchange/1-outbound-connector.ps1`, `2-inbound-connector.ps1`, `3-transport-rule.ps1`, `4-notice-mailbox.ps1`.

## What the gateway already did, from inside its own environment

`eval/azure_smoke.py`, run as the Container Apps job `cmg-smoke` on 28 Dec 2026, over port 25 with STARTTLS:

| Check | Result |
| --- | --- |
| Certificate | STARTTLS with TLS 1.3 presented the certificate for `<gateway-host>`, issued by Let's Encrypt (intermediate YE1), valid to 28 Mar 2027. It verified for that name against public roots only (certifi, no intermediates), so the gateway sends the full chain |
| No tenant header | `550 5.7.1 Not accepted for this organisation` |
| Clean scheduling note | Check said send (model call 0.54 s). The gateway reached the tenant's MX on 25, and Exchange refused the test recipient: `501 5.1.4 Recipient address reserved by RFC 2606`. The gateway answered `451 4.3.0`, as designed for a failed relay. Use a real outside mailbox in the next test |
| Edited approved claim | `550 5.7.1 Not sent: the compliance check returned this email to you. Flagged: Approved text PA-IND-01 was changed; ... Fix: Paste PA-IND-01 from the content library in the CRM without edits. Then send it again. Ref ...` |
| Dinner offer | `250 2.0.0 Held for review id=...` after the check (0.10 s) and the write to blob and table; the job read the hold back from the table |

## Who can connect

Tests on 29 Dec 2026 against the deployed gateway, with the four allow rules in place.

| From | Result |
| --- | --- |
| A Container Apps job in another environment in the same region (egress IP outside the Exchange ranges), to the public IP and the Azure name on 25 | The `220` banner arrives, then **the connection is closed as soon as the client sends `EHLO`**. Nothing reaches the gateway's SMTP handler. Seen in four runs between 17:18 and 18:28 UTC |
| A job in the gateway's own environment, by app name (`cmg-gateway:25`) | **Not filtered**: banner and a `250` reply to `EHLO`. Traffic inside the environment bypasses the allow-list |
| The same job, to the public IP or the Azure name | Banner, then closed at `EHLO`, as from outside |
| Exchange Online (outbound connector) | Connects and delivers as before |

The ingress proxy applies the rules when the client first sends data, and SMTP is server-first, so the proxy has already opened the connection to the gateway and its banner goes out. The gateway sees only the proxy's address, so it can't filter by IP itself.

**Client certificate.** In `log` mode, Exchange Online presented a client certificate on all four connections between 17:49 and 18:11 UTC: `CN=mail.protection.outlook.com`, issued by DigiCert SHA2 Secure Server CA, with `mail.protection.outlook.com` and `*.mail.protection.outlook.com` among its names; status `valid`. The gateway then moved to `require` (18:13 UTC), and Exchange's next connection was accepted as `valid`. A job inside the environment, by app name, without a certificate: STARTTLS completed, then `EHLO` and `MAIL` got `554 Command refused due to lack of security` (18:37 UTC). So `require` closes the gap the allow-list leaves inside the environment.

Behind both: the tenant header check on every message.

To look for the results yourself:

```bash
az monitor log-analytics query -w <workspace-id> --analytics-query \
  "ContainerAppConsoleLogs | where Log has 'starttls' | project TimeGenerated, Log"
```

Refresh the ranges with `infra/exo-smtp-ranges.sh`; Microsoft publishes them through the Microsoft 365 IP address and URL web service.

## Certificate: renewal

The gateway reads the certificate from your Key Vault, secret `<secret-name>` (`azd env get-value CERT_SECRET_NAME`). When that secret gets a new version, for example after a Let's Encrypt renewal, the gateway sees it within 5 minutes and restarts itself to load it. Nothing to change in this deployment.

To use another certificate: `azd env set CERT_VAULT_ID <key-vault-resource-id>`, `azd env set CERT_SECRET_NAME <secret>`, `azd env set SMTP_HOSTNAME <gateway-host>`, then `azd up`. Without these three, `azd up` falls back to a self-signed certificate, which Exchange won't accept.

## Holds: list, release, reject, reveal

The hold store is reachable only from the gateway's VNet, so run the admin command as a job in its environment, for example by reusing `cmg-smoke` with another command:

```bash
az containerapp job update -g rg-context-mail-gateway -n cmg-smoke \
  --command /app/.venv/bin/python --args gateway/admin.py list
az containerapp job start -g rg-context-mail-gateway -n cmg-smoke
```

Checked on 28 Dec 2026: `list` from the job returned the smoke test's hold. The job is left set to `list`; to rerun the smoke test, set `--args eval/azure_smoke.py <smart host>`.

`release <id> <officer>` relays the held message to Exchange; `reject <id> <officer>` closes it. The job needs the gateway's settings for release, copied from the app: `DELIVERY`, `RELAY_HOST` and `TLS_CERT_SECRET_URI`, or with the Graph relay `DELIVERY`, `RELAY_TRANSPORT=graph` and `APPROVED_TOKEN_SECRET_URI`. Without `DELIVERY` the command refuses to release: it would otherwise hand the message to the mock and mark the hold released with nothing sent. It prints the delivery used and its reply (`250 ...` from the relay, `202 Accepted request-id=...` from Graph); if delivery fails the hold stays pending.

`archive <id>...` takes test holds out of the live store without losing them: the original and the full stored row are copied to `holds/archive/<id>.eml` and `.json` in the same private storage, then the row and the live blob are removed; it prints what a reviewer saw and the decision. Pass the IDs as separate arguments.

`list` prints what a reviewer sees, one JSON line per pending hold: the queue, when it arrived, how many recipients, the reasons (what was flagged and why) and the redacted text, the same text the model read, with names from the headers, greetings, signatures and titles, common first names, email addresses, phone numbers and ten-digit IDs replaced by tokens. `list` shows no sender or recipient addresses; the [officer API](officer-api.md) shows them to a reviewer with the `Holds.Review` role. The original is kept for release. `reveal <id> <officer> <reason>` prints it, and records who, when and why on the hold and in the log; it refuses an empty reason. The redaction is pattern based: names without a title, and identifiers in other formats, get through.

## Scale down after the tests, scale up for the demo

These commands have not been run against this deployment yet. Check the result of each one when the tests are finished.

```bash
RG=rg-context-mail-gateway
# Down: stop the gateway's replicas and release the D4 node
REV=$(az containerapp show -g $RG -n cmg-gateway --query properties.latestRevisionName -o tsv)
az containerapp revision deactivate -g $RG -n cmg-gateway --revision $REV
az containerapp env workload-profile update -g $RG -n cae-cmg --workload-profile-name dedicated --min-nodes 0 --max-nodes 1

# Up: one node, then the revision
az containerapp env workload-profile update -g $RG -n cae-cmg --workload-profile-name dedicated --min-nodes 1 --max-nodes 1
az containerapp revision activate -g $RG -n cmg-gateway --revision $REV
```

The NAT gateway, its IP and the environment stay, so the egress IP and the smart host name don't change. Scaled down, the deployment still costs about $4.95 a day (estimate below). `azd down` removes everything, including the egress IP, which the Exchange rule and connector name.

## What it costs

Estimate from Azure list prices for East US 2 (Azure Retail Prices API and the public pricing pages, read 28 Dec 2026), USD:

| Resource | Running, per day | Scaled down, per day |
| --- | --- | --- |
| Container Apps, Dedicated D4 node (4 vCPU at $0.057, 16 GiB at $0.005 an hour) | 7.40 | 0 |
| Container Apps, Dedicated plan management ($0.10 an hour) | 2.40 | 2.40 |
| NAT gateway ($0.045 an hour) | 1.08 | 1.08 |
| Two Standard static public IPs (NAT, and the environment's ingress) | 0.24 | 0.24 |
| Four private endpoints ($0.01 an hour each; the fourth reaches the certificate's vault) | 0.96 | 0.96 |
| Container registry, Basic | 0.17 | 0.17 |
| Three private DNS zones, Key Vault, storage, Log Analytics | under 0.20 | under 0.10 |
| **Total** | **about 12.45** | **about 4.95** |
| Model calls | per email (Microsoft-Decision-1.1, measured: $0.019 to $0.028 per 1,000 emails, [evaluation.md](evaluation.md#throughput-and-cost)) | 0 |
