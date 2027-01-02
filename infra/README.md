# Infrastructure

`azd up` from the repo root deploys everything here. Placeholders only in files: nothing names a real tenant, subscription or address. Values for one deployment live in the azd environment (`.azure/`, not in git).

| File | What it makes |
| --- | --- |
| `../azure.yaml` | The azd project: one service (`gateway`, the Dockerfile, on Container Apps) and a postprovision hook |
| `main.bicep` | Subscription scope: the resource group, the gateway module, and the role on the existing Foundry resource |
| `main.parameters.json` | Maps azd environment values to parameters |
| `modules/gateway.bicep` | VNet, a Standard NAT gateway with a static IP on the app subnet, a Container Apps environment created after it with a Dedicated D4 profile, the gateway app with external TCP ingress on 25, a user-assigned identity, Key Vault, storage for held mail and the audit record (blob and container soft delete for 30 days, a `CanNotDelete` lock); with `DRAFT_REGISTRATION=on`, a `drafts` container for registered drafts and a lifecycle rule that deletes each one a day after it expires ([docs/draft-registration.md](../docs/draft-registration.md)), container registry, Log Analytics with the Key Vault audit log and the blob read, write and delete logs, and a workspace-based Application Insights resource with local authentication off, where both apps send traces, metrics and logs with their identity (Monitoring Metrics Publisher; [docs/observability.md](../docs/observability.md)) |
| `modules/alerts.bicep` | Only with `ALERT_EMAIL`: an action group with that address, two log alerts (the gateway answered `451`; an audit record wasn't written) and, with `BUDGET_USD`, a monthly budget on the resource group |
| `modules/foundry-alert.bicep` | Only with `ALERT_EMAIL`: a metric alert on the Foundry resource when the decision model's deployment answers `429` |
| `modules/foundry-role.bicep` | Cognitive Services User on the Foundry resource: for the gateway's identity, or the check's agent identity when set ([docs/agent-identity.md](../docs/agent-identity.md)), and for the officer API's identity with draft registration on |
| `modules/cert-access.bicep` | With your own certificate: Key Vault Secrets User on that one secret, for the gateway's identity and the officer API's |
| `hooks/postprovision.sh` | Without your own certificate: creates a self-signed one (dev only) in the gateway's Key Vault, then restarts the app |
| `publish-pack.sh` | Makes nothing new: pushes a pack folder as a one-layer image to the gateway's registry and sets `PACK` to it by digest on the gateway and officer apps. `--dry-run` only loads the pack and prints the image name |
| `check-deployment.sh` | Makes nothing: a read-only check of the app, the NAT's public IP against `GATEWAY_EGRESS_IP`, the IP on Spamhaus ZEN, DNS for the SMTP host name, and `ALLOWED_TENANT_ID` |
| `exchange/1-outbound-connector.ps1` | Rule-scoped outbound connector to the gateway, disabled |
| `exchange/2-inbound-connector.ps1` | Certificate-based inbound connector for the return leg (no sender IPs), disabled |
| `exchange/3-transport-rule.ps1` | The routing rule, in audit mode, with `-RuleErrorAction Defer` |
| `exchange/remove-all.ps1` | Removes all three |
| `exchange/rule-watch.sh`, `exchange/rule-watch.ps1` | Optional, after the rule is on: a Container Apps job in the gateway's environment that reads the routing rule and the connector every 15 minutes, as its own managed identity federated to an app with `Exchange.ManageAsApp` and View-Only Configuration (no secret), and the log alert `cmg-routing-rule-changed`: it fires when the rule is disabled, changed, outranked, its connector is off, or the watch stops reporting. `--test-fire` makes a one-off run expect `Disabled`, so the alert fires without touching the rule |

Before `azd down`, remove the storage account's delete lock (`keep-held-mail-and-audit`); the command is in [docs/operator-guide.md](../docs/operator-guide.md#reset-and-remove). `STORAGE_DELETE_LOCK=false` leaves the lock out of a throwaway deployment.

The README's "Deploy with azd" section has the steps and the settings. `docs/exchange-handoff.md` has the values from the current deployment and what to set in Exchange.

## Port 25

Azure blocks outbound TCP 25 on most subscription types. Enterprise Agreement and MCA-E subscriptions are not blocked. Receiving on 25 is not blocked anywhere. Check your subscription before you build the return leg. See `docs/exchange-setup.md`.
