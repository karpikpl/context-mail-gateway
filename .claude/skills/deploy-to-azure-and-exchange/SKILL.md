---
name: deploy-to-azure-and-exchange
description: "Deploy context-mail-gateway to Azure with azd and hand it over to Exchange Online: the certificate, the outbound and inbound connectors, the transport rule and the checks after each step. Use when a person asks to deploy the gateway, wire Exchange to it, rotate its certificate, or tighten who may connect. Creates billable resources and changes mail flow, so it needs an explicit request."
---

# Deploy the gateway and wire Exchange

Sources of truth: the README section "Deploy with azd", `docs/operator-guide.md`, `docs/exchange-setup.md` (reasons and pitfalls) and `docs/exchange-handoff.md`. Read them before step 1. This skill gives the order and the checks.

Two roles are involved. An Azure role runs `azd`. An Exchange administrator runs the scripts in `infra/exchange/`. `azd` never touches Exchange. If you are an agent, prepare the commands and let the person with each role run them, unless they told you to run them.

## Before you start

- An Azure subscription that allows outbound TCP 25 (most types block it: `docs/exchange-setup.md#port-25`), quota for one Dedicated D4 Container Apps node, `azd`, Azure CLI and Docker.
- A Foundry resource with a decision model deployment.
- A public CA certificate for `<gateway-host>`, a name that is an accepted domain in the tenant, stored as a Key Vault secret (PEM or PKCS#12). Exchange validates it on the way out and identifies the gateway by it on the way back. Without it `azd` writes a self-signed certificate, which is for dev only: Exchange won't accept it.

## Steps

1. Set the environment and deploy.

   ```bash
   azd env new <env-name> --location <region>
   azd env set FOUNDRY_RESOURCE_GROUP <foundry-resource-group>
   azd env set FOUNDRY_ACCOUNT_NAME <foundry-resource>
   azd env set DECISION_DEPLOYMENT <decision-deployment>
   azd env set RELAY_HOST <tenant-domain-prefix>.mail.protection.outlook.com
   azd env set ALLOWED_TENANT_ID <tenant-id>
   azd env set PACK pharma                       # or finance, or oci://<registry>/packs/<name>@sha256:<digest>
   azd env set CERT_VAULT_ID <key-vault-resource-id>
   azd env set CERT_SECRET_NAME <secret-name>
   azd env set SMTP_HOSTNAME <gateway-host>
   azd env set NOTICE_FROM compliance@<your-domain>
   azd up
   ```

2. Collect the two values Exchange needs, and point DNS at the gateway.

   ```bash
   azd env get-value GATEWAY_FQDN        # CNAME <gateway-host> to this
   azd env get-value GATEWAY_EGRESS_IP   # the transport rule's only exception
   ```

3. Run `infra/check-deployment.sh` (read-only: the app, the NAT IP, the blocklist lookup, DNS, the tenant setting). Then check the gateway from inside its own environment before Exchange sees it: run `eval/azure_smoke.py <gateway-host>` as a Container Apps job (`docs/exchange-handoff.md`). Check the egress IP against public blocklists too; a listed IP is refused on the return leg until the inbound connector recognises the gateway.

4. Exchange administrator, in Exchange Online PowerShell after `Connect-ExchangeOnline`. Add `<gateway-host>` as an accepted domain first. Every script supports `-WhatIf`.

   ```powershell
   ./infra/exchange/1-outbound-connector.ps1 -GatewayHost <gateway-host>     # created disabled, used only by the rule
   ./infra/exchange/2-inbound-connector.ps1  -GatewayHost <gateway-host>     # by certificate, no sender IPs, created disabled
   ./infra/exchange/3-transport-rule.ps1     -Group <field-group> -GatewayIp <gateway-egress-ip>   # starts in audit mode
   ```

   Then enable the two connectors. Enabling the inbound connector can need Microsoft Support. Until it is enabled, Exchange may refuse the return leg for a new IP; the documented stopgaps are `NOTICE_TRANSPORT=graph` (with `infra/exchange/4-notice-mailbox.ps1`) and `RELAY_TRANSPORT=graph` (`docs/exchange-setup.md`).

5. Start with one test mailbox in `<field-group>`. With the rule in audit mode, send one external email and confirm in message trace that the rule matched. Then switch the rule to enforce (`Set-TransportRule -Identity "Field mail to compliance gateway" -Mode Enforce`) and send three emails: a clean one, one with an edited approved block, one with an offer of value.

6. Tighten who may connect: when the gateway log shows `starttls {... "status": "valid"}` for Exchange's client certificate, set `azd env set EXO_CLIENT_CERT require` and `azd provision`.

7. Optional, for a review screen: `infra/officer-app.sh --assign-group <reviewers-group-object-id>`, then `azd provision` creates the officer API. See the skill `review-held-mail`.

Certificate renewal: put the new version in the same Key Vault secret. The gateway looks every five minutes and restarts to load it.

To remove: `./infra/exchange/remove-all.ps1` first (so no mail is routed to a gateway that is gone), then remove the storage account's delete lock (the command is in `docs/operator-guide.md`, "Reset and remove"), then `azd down`.

## Check success

- `azd up` ends without errors, and the gateway log has `listening on 0.0.0.0:2525, STARTTLS on, ... model foundry:<deployment>`.
- The smoke test prints: `550 5.7.1 Not accepted for this organisation` without the tenant header, `250` for the clean message (or `451` while the return leg isn't set up), `550` with the reason for the edited claim, `250 ... Held for review` for the offer.
- After step 5: the clean email arrives at the outside mailbox with an `X-Gateway-Check: checked; ...` header; the edited one comes back to the sender with what was flagged, why and how to fix it; the third is in `GET /api/holds`.
- Message trace shows the relayed copy is not routed to the gateway a second time.
- Stop the gateway app for a minute and send one email: it stays queued in Exchange and is delivered after the app is back. Nothing goes out unchecked.

## Never

- Never run `azd up`, `azd down` or any Exchange script unless a person asked for exactly that. Never run them from CI.
- Never add a header exception such as "X-Gateway-Check exists" to the transport rule. A sender can set headers; the exception is the gateway's egress IP only. (The Graph relay's secret header is the one documented exception, and it is a stopgap.)
- Never create the rule without `-RuleErrorAction Defer`. The default lets mail out unchecked when the rule fails.
- Never add `-SenderIPAddresses` to the inbound connector. It is identified by the certificate.
- Never leave `ALLOWED_TENANT_ID` unset, and never set `TLS_MODE=off`, `MODEL=mock`, `DELIVERY=mock` or `AUDIT_STORE=off` in a deployment.
- Never grant tenant-wide Graph `Mail.Send`. Scope it to one mailbox or group with Exchange RBAC for Applications.
- Never write a tenant ID, subscription ID, host name, IP address or certificate into a file in this repo. Deployment values live in the azd environment (`.azure/`, not in git).
- Never switch the rule to enforce for the whole group before the test mailbox passes step 5.
