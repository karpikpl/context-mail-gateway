# Exchange Online setup: route field mail through the gateway

The routing itself is standard. Microsoft documents it as integrating an email add-on service ([Learn](https://learn.microsoft.com/exchange/mail-flow-best-practices/use-connectors-to-configure-mail-flow/integrate-office-365-with-an-email-add-on-service)), and DLP vendors use the same wiring. The details that matter are the certificate, the loop guard, the fixed egress IP and failing closed.

Placeholders used below:

| Placeholder | What it is |
| --- | --- |
| `<tenant-domain>` | Your Microsoft 365 domain |
| `<gateway-host>` | DNS name Exchange connects to, a CNAME to the gateway. It is also the name on the gateway's certificate, which must come from a public CA, and it must be an accepted domain in the tenant |
| `<gateway-ip>` | The gateway's fixed outbound IP, from the NAT gateway (`azd env get-value GATEWAY_EGRESS_IP`) |
| `<field-group>` | The group whose external mail is checked |

## The certificate comes first

Both connectors trust the gateway by its certificate, so it has to be one Exchange accepts:

- **Issued by a public CA** for `<gateway-host>`, with the full chain. The outbound connector validates the chain and the name (`-TlsSettings DomainValidation`); a self-signed certificate fails that.
- **`<gateway-host>` is an accepted domain in the tenant**, verified by a DNS TXT record. The inbound connector identifies the gateway only by the name on the certificate it presents on the return leg.

`azd up` creates a self-signed certificate when none is given. That is for local and dev use only. For Exchange, point the deployment at a CA certificate in your own Key Vault: `azd env set CERT_VAULT_ID <key-vault-resource-id>`, `azd env set CERT_SECRET_NAME <secret>`, `azd env set SMTP_HOSTNAME <gateway-host>`, then `azd up`. The deployment grants the gateway's identity read access to that secret only, and adds a private endpoint to that vault in the gateway's VNet. PEM and PKCS#12 secrets both work.

## Four pieces in Exchange, and an optional fifth for notices

1. **Accepted domain** for `<gateway-host>`, verified with a DNS TXT record.
2. **Outbound connector** to `<gateway-host>`, rule-scoped (`-IsTransportRuleScoped $true`), `-TlsSettings DomainValidation -TlsDomain <gateway-host>`. It carries nothing until a rule points at it. Script: `infra/exchange/1-outbound-connector.ps1`.
3. **Inbound connector** for the return leg, certificate-based: `-ConnectorType OnPremises -RequireTls $true -RestrictDomainsToCertificate $true -TlsSenderCertificateName <gateway-host>`, with **no `-SenderIPAddresses`**. Microsoft's FAQ for this scenario: "don't use the SenderIPAddresses parameter ... Only a unique certificate domain from the third party service is allowed and the domain must be an accepted domain in your organization" ([Learn, inbound connector FAQ](https://learn.microsoft.com/exchange/mail-flow-best-practices/use-connectors-to-configure-mail-flow/inbound-connector-faq)). The same FAQ says an OnPremises inbound connector can be created disabled, and enabling it then needs Microsoft Support with a business justification. Script: `infra/exchange/2-inbound-connector.ps1`.
4. **Transport rule**: from members of `<field-group>`, sent to outside recipients, route to the outbound connector, except when the sender IP is `<gateway-ip>`. Fails closed with `-RuleErrorAction Defer`. Script: `infra/exchange/3-transport-rule.ps1`.
5. **Notice mailbox, optional**: with `NOTICE_TRANSPORT=graph`, a shared mailbox and `Application Mail.Send` scoped to it ([below](#return-notices-over-the-relay-or-graph-with-mailsend-for-one-mailbox)). Script: `infra/exchange/4-notice-mailbox.ps1`. The default, `smtp`, sends notices over the return leg and needs nothing more.

The gateway sends checked mail back to `<tenant-domain-prefix>.mail.protection.outlook.com` on port 25, presenting the same certificate as its client certificate. That return leg, for relayed mail and for SMTP notices alike, works only through an inbound connector that Exchange recognises. Without one, Exchange treats the gateway as an anonymous internet sender and checks its Azure IP against reputation lists; in the test tenant it answered `550 5.7.1 ... blocked using Spamhaus`. The documented pattern is the certificate-based connector in step 3, which may need Microsoft Support to enable; until then, the test tenant used an IP-based OnPremises inbound connector for `<GATEWAY_EGRESS_IP>`.

```powershell
New-OutboundConnector -Name "To compliance gateway" -ConnectorType OnPremises `
  -IsTransportRuleScoped $true -UseMxRecord $false -SmartHosts <gateway-host> `
  -TlsSettings DomainValidation -TlsDomain <gateway-host> -CloudServicesMailEnabled $true

New-InboundConnector -Name "From compliance gateway" -ConnectorType OnPremises -SenderDomains * `
  -RequireTls $true -RestrictDomainsToCertificate $true -TlsSenderCertificateName <gateway-host> `
  -CloudServicesMailEnabled $true

New-TransportRule -Name "Field mail to compliance gateway" -Priority 0 `
  -FromMemberOf <field-group> -SentToScope NotInOrganization `
  -RouteMessageOutboundConnector "To compliance gateway" `
  -ExceptIfSenderIpRanges <gateway-ip> -StopRuleProcessing $true `
  -RuleErrorAction Defer -Mode Audit
```

## Return notices: over the relay, or Graph with Mail.Send for one mailbox

A returned email reaches the rep as a branded notice ("Your email was not sent") from `NOTICE_FROM`, an address on an accepted domain such as `compliance@<your-domain>`. `NOTICE_TRANSPORT` picks how it is sent:

- **`smtp` (default).** The gateway sends the notice over its return leg, the relay to `<tenant-domain-prefix>.mail.protection.outlook.com` on 25 with STARTTLS and its certificate, the same path approved mail takes. Nothing to grant. The notice is an ordinary inbound message to the rep; no copy is kept in a mailbox. It only works when Exchange recognises the gateway on the return leg. Until it does, Exchange checks the egress IP's reputation, and a cloud IP with none is refused (`550 5.7.1 ... blocked using Spamhaus` in the test tenant).
- **`graph` (recommended while the relay IP has no reputation).** The gateway calls Graph `sendMail` as the `NOTICE_FROM` mailbox with its managed identity, so a copy lands in that mailbox's Sent Items, where Compliance can see every notice. It needs the permission below. Until the permission works, the gateway returns by `550 5.7.1` and logs `notice mailbox: not ready, returning by NDR`.

The rest of this section is for `graph` only.

A returned email reaches the rep as a branded notice ("Your email was not sent") from a shared mailbox, sent through Microsoft Graph `sendMail` with the gateway's managed identity. The identity gets `Application Mail.Send` through Exchange RBAC for Applications, scoped to that one mailbox. Grant nothing in Entra ID: an Entra `Mail.Send` app role lets the identity send as every mailbox in the tenant, and Exchange permissions add to Entra grants rather than narrowing them ([Learn, RBAC for Applications](https://learn.microsoft.com/exchange/permissions-exo/application-rbac)).

Values from `azd env get-values`: `GATEWAY_IDENTITY_CLIENT_ID` (the managed identity's application ID) and `GATEWAY_IDENTITY_PRINCIPAL_ID` (its service principal object ID). Script: `infra/exchange/4-notice-mailbox.ps1`. The commands, for an Exchange administrator in Organization Management:

```powershell
Connect-ExchangeOnline

# The shared mailbox the notices come from (skip if it exists). No licence needed.
New-Mailbox -Shared -Name "Compliance notices" -DisplayName "Compliance notices" `
  -PrimarySmtpAddress <notice-mailbox>

# Exchange's pointer to the gateway's managed identity.
New-ServicePrincipal -AppId <gateway-identity-client-id> -ObjectId <gateway-identity-principal-id> `
  -DisplayName "context-mail-gateway"

# A scope that holds only that mailbox, and Mail.Send limited to it.
New-ManagementScope -Name "context-mail-gateway notice mailbox" `
  -RecipientRestrictionFilter "PrimarySmtpAddress -eq '<notice-mailbox>'"
New-ManagementRoleAssignment -Name "context-mail-gateway Mail.Send" -Role "Application Mail.Send" `
  -App <gateway-identity-client-id> -CustomResourceScope "context-mail-gateway notice mailbox"

# Check: InScope True for the notice mailbox, False for any other.
Test-ServicePrincipalAuthorization -Identity <gateway-identity-client-id> -Resource <notice-mailbox>
Test-ServicePrincipalAuthorization -Identity <gateway-identity-client-id> -Resource <any-other-mailbox>
```

In Entra ID, check that the identity has no Microsoft Graph app role, so the Exchange scope is the only grant:

```bash
az rest --method get --url "https://graph.microsoft.com/v1.0/servicePrincipals/<gateway-identity-principal-id>/appRoleAssignments"
# expect: "value": []
```

Then point the gateway at the mailbox: `azd env set NOTICE_FROM <notice-mailbox>`, `azd env set NOTICE_TRANSPORT graph` and `azd provision`. Changes to application permissions reach Graph after 30 minutes to 2 hours. Until then, and whenever the permission is missing, the gateway returns mail the old way, `550 5.7.1` with the reason in Exchange's bounce, and logs `notice mailbox: not ready, returning by NDR`. It checks the permission every 5 minutes with a send that has no recipients, which Graph refuses after checking the permission, so nothing is sent. `RETURN_MODE=ndr` turns notices off.

## Fail closed at the rule: `-RuleErrorAction Defer`

A transport rule has an error action. The default is `Ignore`: if Exchange can't process the rule for a message, the message carries on as if the rule didn't exist. For this rule that means the message goes to the recipient **unchecked**. With `Defer`, Exchange defers the message and runs the rule again later ([Learn, New-TransportRule `-RuleErrorAction`](https://learn.microsoft.com/powershell/module/exchangepowershell/new-transportrule)).

The gateway fails closed on its side (451 when the check, the hold store or the relay fails). `Defer` closes the same gap one step earlier, in Exchange.

## The loop guard has to be the IP, not the header

When the gateway sends mail back, Exchange runs the rules again. Without an exception, the mail goes straight back to the gateway. Microsoft's own example uses a header the service stamps as the exception.

That doesn't hold for this use. A user can set any `X-` header on their own message through Microsoft Graph (`internetMessageHeaders`). If the rule skips mail with the header, a rep can skip the check. Adding the header as a second exception doesn't help either, because exceptions in one rule are OR.

So the rule's only exception is the gateway's fixed egress IP. The gateway still adds `X-Gateway-Check: checked; id=<uuid>` to mail it sends, for audit only, and drops any copy of that header that arrives from outside.

`gateway/loopguard.py` models both designs and `tests/test_loopguard.py` shows the header design failing.

Tested 27 to 28 Dec 2026 in a test tenant, with rules that only stamped headers:

| Check | Result |
| --- | --- |
| Can a sender fake the audit header? | Yes. A message sent through Graph with the header reached transport with it, and a rule matching the header fired |
| Route unless sender IP is the gateway's | Worked. The faked-header message to an outside recipient still matched the routing rule |
| Does `SenderIpRanges` see the IP of a server sending on 25? | Yes. Mail sent on 25 from a NAT gateway's IP matched, 2 of 2 |
| Alternative: a first rule that strips the header unless the IP is the gateway's | Also worked. Later rules saw the stripped message. Kept as a fallback |

## Approved mail over Graph (`RELAY_TRANSPORT=graph`)

A stopgap for one situation: **the relay's IP has no reputation and the certificate-based inbound connector isn't enabled yet.** Until Exchange recognises the gateway on the return leg, every approved message relayed on 25 is refused (`550 5.7.1 ... blocked using Spamhaus` in the test tenant), so nothing approved is delivered. With `RELAY_TRANSPORT=graph` the gateway submits approved mail through Microsoft Graph instead. Switch back to `smtp` (the default) once the inbound connector is enabled.

**What it does.** For each message the check sends, and for each hold an officer releases, the gateway calls `POST /users/{sender}/sendMail` as the envelope sender, with its managed identity, with the original MIME base64-encoded and `Content-Type: text/plain`. It adds one header, `X-CMG-Approved: <token>`. The token is the Key Vault secret `cmg-approved-token` in the gateway's own vault (`APPROVED_TOKEN_SECRET_URI`, set by `azd provision`), read with the identity's existing Key Vault Secrets User role, re-read every 5 minutes (`APPROVED_TOKEN_TTL`) and never logged or put in the app's settings.

**What the Exchange administrator sets** (not this repo):

| Piece | Setting |
| --- | --- |
| Permission | `Application Mail.Send` for the gateway identity through Exchange RBAC for Applications, with a management scope holding only `<field-group>` (for example `New-ManagementScope -RecipientRestrictionFilter "MemberOfGroup -eq '<group DN>'"`). Nothing in Entra ID, as for the notice mailbox |
| Routing rule | A second exception on the routing rule: header `X-CMG-Approved` matches `^<token>$`. Graph submissions don't come from the egress IP, so the IP exception doesn't match them |
| Strip rule, recommended | A rule after the routing rule that removes `X-CMG-Approved` (`-RemoveHeader X-CMG-Approved`), so the token doesn't travel to recipients |

**Headers.** The body is sent byte for byte. The header block is the original's, minus the headers below, plus `X-CMG-Approved` and a `Bcc` for envelope recipients that To and Cc don't name (Graph reads recipients from the headers; Exchange handed the gateway the recipients in the envelope). Everything else stays, including From, To, Cc, Subject, Date, Thread-Index and Thread-Topic, In-Reply-To, References, the Content headers and `X-Gateway-Check`.

| Dropped | Why |
| --- | --- |
| `X-MS-Exchange-*` (Organization, CrossTenant, Transport and the rest) | Exchange's state from the first pass: authentication, tenant identity, spam confidence, routing marks. In a new submission they would claim state that submission doesn't have; Exchange stamps them again |
| Other `X-MS-*`: `X-MS-Office365-Filtering-*`, `X-MS-Has-Attach`, `X-MS-TNEF-Correlator`, `X-MS-PublicTrafficType`, `X-MS-TrafficTypeDiagnostic` | First-pass stamps; restamped |
| `X-Microsoft-Antispam*`, `X-Forefront-Antispam-Report*`, `X-EOP*` | Spam and attribution verdicts from the first pass |
| `Received`, `Return-Path`, `Received-SPF`, `Authentication-Results`, `X-Originating-IP` | Trace and authentication results of the first hop. A new submission gets its own |
| `ARC-*`, `DKIM-Signature` | Seals and signatures over the first pass. Exchange signs the new message on the way out |
| `Bcc` | Rebuilt from the envelope |
| `X-CMG-Approved` | Any copy that came in. Only the gateway sets it |

`Message-ID` is kept. If Graph answers `400` with it, the gateway tries once more without it and logs `retried_without_message_id`. Each submission logs `relay graph {...}` with the status, Graph's `request-id`, the names of the dropped headers and the recipient counts; never the token or an address.

**Errors.** `202` means sent. Anything else (`400`, `401`, `403`, `413`, `429`, `5xx`), a network error, or no token is a delivery failure: in the SMTP session the gateway answers `451` and Exchange keeps the message queued and retries, as with the SMTP relay; on release the hold stays pending and the release can be run again. A `403` usually means the sender is outside the `Mail.Send` scope.

**Trade-offs.**

- **The message is re-submitted, not relayed.** Exchange treats it as a new message from the sender's mailbox: it runs the transport rules and DLP again, and the transport headers and timestamps are new.
- **A copy lands in the sender's Sent Items.** A MIME `sendMail` always saves one, so the rep sees the email twice there: Outlook's original and the gateway's submission.
- **The header is a shared secret, and it must be rotated.** Anyone who has the value can send a message past the gateway; this is why the IP is the loop guard for `smtp` ([above](#the-loop-guard-has-to-be-the-ip-not-the-header)). The value can be read where the header survives: in recipients' copies unless the strip rule removes it, and possibly in the Sent Items copy. To rotate: make the rule's pattern accept the old and the new value, write the new value to `cmg-approved-token`, wait 5 minutes, then remove the old value from the pattern.
- **It isn't the documented add-on pattern.** Microsoft documents the certificate-based inbound connector for this ([Learn](https://learn.microsoft.com/exchange/mail-flow-best-practices/use-connectors-to-configure-mail-flow/integrate-office-365-with-an-email-add-on-service)). Graph is a workaround with a wider permission (`Mail.Send` as every member of the field group) and a weaker loop guard.
- **Recipients.** In To or Cc but not in the envelope, for example an internal recipient Exchange delivered directly, a recipient gets the message again; the log counts them (`header_only_recipients`). The kept Message-ID may let Exchange drop the duplicate.
- **Size.** Graph limits a `sendMail` request to 4 MB, and base64 adds a third, so a message over about 3 MB gets `413` and stays queued or held.
- **Send on behalf.** The submission is made as the envelope sender. A message whose From is another mailbox needs that permission too, or Graph answers `403`.

```bash
azd env set RELAY_TRANSPORT graph     # back to smtp when the inbound connector is enabled
azd provision
```

## The gateway needs a fixed egress IP

The loop guard only works if the gateway's own mail always comes from the same address. On Azure Container Apps that took more than one try.

| Setup (27 Dec 2026, test subscription) | Source IPs seen |
| --- | --- |
| Consumption profile, and a Dedicated profile in an environment whose subnet got its NAT gateway after the environment was created | 8 different IPs in 9 runs, across both |
| Dedicated (D4) profile in a new environment, on a subnet that had a Standard NAT gateway before the environment was created | The NAT IP every time |

`infra/modules/gateway.bicep` builds the last one. Container Apps supports the Standard NAT SKU only, which is zonal. Azure Functions with VNet integration also reached Exchange Online on 25 through a StandardV2 NAT gateway, with the expected fixed IP (24 Dec 2026). That is the zone-redundant option for the return leg ([high-availability.md](high-availability.md)).

## Who can connect to the gateway

The outbound connector is the only intended client, and three checks stand between the internet and the model, outermost first:

1. **Ingress allow-list.** `allowedSmtpSourceRanges` in `infra/main.bicep` (default: Exchange Online's four IPv4 ranges for SMTP) becomes the app's `ipSecurityRestrictions`. The ranges are public Microsoft data: endpoint set 10 (`*.mail.protection.outlook.com`, TCP 25) of service area Exchange in the [Microsoft 365 IP address and URL web service](https://learn.microsoft.com/microsoft-365/enterprise/microsoft-365-ip-web-service). `infra/exo-smtp-ranges.sh` prints the current list (`--bicep` prints it as the array body); compare it with the parameter when Microsoft publishes a change, then `azd provision`. In our test (29 Dec 2026, [exchange-handoff.md](exchange-handoff.md#who-can-connect)) a client outside the ranges still received the gateway's `220` banner, because SMTP is server-first and the ingress proxy applies the rules when the client first sends data; at `EHLO` the connection was closed. A job inside the gateway's environment that connects by app name is not filtered at all. The gateway can't filter by IP itself: it sees the ingress proxy's address, not the client's.
2. **Tenant header.** Every Microsoft 365 tenant sends from the same Exchange ranges, so even a working allow-list admits other tenants. The gateway refuses mail without your `X-MS-Exchange-CrossTenant-Id` (`ALLOWED_TENANT_ID`).
3. **Exchange Online's client certificate.** During STARTTLS the gateway asks the client for its certificate (`EXO_CLIENT_CERT`), the way hybrid Exchange receive connectors identify Exchange Online. It validates the chain against public roots and checks for `mail.protection.outlook.com` or `*.mail.protection.outlook.com`. `log` (the default) accepts the session and logs what was presented; `require` refuses every command after STARTTLS (`554`) unless the certificate is valid, which also covers clients inside the environment that the allow-list doesn't see. `off` doesn't ask. In the test tenant Exchange Online presented a valid certificate on every connection. Exchange's certificate carries the serverAuth key usage only, which OpenSSL rejects for a client certificate, so the gateway takes the certificate at the TLS layer and validates it itself afterwards (`gateway/exo_cert.py`). Switch to `require` only after the log shows `"status": "valid"` for your tenant's mail.

## Port 25

- Azure blocks outbound TCP 25 on most subscription types. Enterprise Agreement and MCA-E are the exceptions ([Learn](https://learn.microsoft.com/azure/virtual-network/troubleshoot-outbound-smtp-connectivity)). Receiving on 25 is not blocked.
- Microsoft lists VMs, scale sets, Azure Firewall, and App Service or Functions with VNet integration as able to send on 25. It calls sending on 25 from other platform services unsupported, and Container Apps is one of them.
- In the test subscription a Container Apps job reached the Exchange Online MX on 25 with STARTTLS and TLS 1.3 (24 Dec 2026). Working in a test is not the same as supported. For production, send from Functions with VNet integration, or from wherever your platform team already allows 25.
- Exchange Online inbound connectors take port 25 only, so a 587 relay can't carry the return leg.

## Common pitfalls

| Pitfall | What goes wrong | Do this instead |
| --- | --- | --- |
| Rule error action left at `Ignore` | If Exchange can't process the rule, the message is delivered unchecked | `-RuleErrorAction Defer` |
| Loop guard on a header | A rep sets the header through Graph and skips the check | Except on the gateway's fixed egress IP only |
| Egress IP that changes | Checked mail comes back from an unknown IP and loops to the gateway | Dedicated workload profile in an environment created after its subnet's NAT gateway |
| Consumption profile | Same as above: 8 different source IPs in 9 runs | Dedicated profile |
| Legacy Log Analytics destination on the environment | Queries return no app logs | Azure Monitor destination plus a diagnostic setting |
| Answering 250 before the held message is stored | A crash loses the message; Exchange has already forgotten it | Store first, then 250; 451 if the write fails |
| Trusting an IP allow-list on the gateway | Every Microsoft 365 tenant sends from the same Exchange ranges, so another tenant can point a connector at your gateway | Check `X-MS-Exchange-CrossTenant-Id` (`ALLOWED_TENANT_ID`) |
| Reading the SMTP banner as proof the allow-list is off | On TCP ingress the proxy lets the server's banner out and closes the connection at the client's first command | Test with `EHLO`, not a bare connect |
| Assuming the allow-list covers the environment | Another app or job in the same Container Apps environment reaches the gateway by app name, unfiltered | `EXO_CLIENT_CERT=require`, and keep untrusted workloads out of the environment |
| Verifying Exchange's client certificate with OpenSSL's default client check | Exchange's certificate has serverAuth only; OpenSSL aborts the handshake and Exchange queues the mail | Accept it at the TLS layer and validate it as a server certificate for `mail.protection.outlook.com` (what `gateway/exo_cert.py` does) |
| `example.com` as a test recipient | Exchange rejects it at submit and no rule runs | A real outside mailbox you control |
| Expecting a friendly top section in the NDR | Exchange writes its own generic text for a 5.7.1; the gateway's reason is in the error line | Put what, why and how to fix in the 550 line itself (`checker/notice.py`) |
| A self-signed certificate on the gateway | The outbound connector's domain validation fails, and the inbound connector has no accepted-domain name to trust | A public CA certificate for a name that is an accepted domain (`CERT_VAULT_ID`, `CERT_SECRET_NAME`) |
| `-SenderIPAddresses` on the inbound connector | Not the documented pattern for an add-on service; Microsoft allows only a unique certificate domain there | Certificate only; keep the IP for the transport rule's loop guard |
| No inbound connector Exchange recognises on the return leg | Exchange treats the gateway as an anonymous sender and checks the Azure IP's reputation. In the test tenant, relayed mail and SMTP notices got `550 5.7.1 Service unavailable, Client host [<GATEWAY_EGRESS_IP>] blocked using Spamhaus ... AS(1440)` | The certificate-based inbound connector (may need Microsoft Support to enable). Until then, the test tenant used an IP-based OnPremises inbound connector for `<GATEWAY_EGRESS_IP>` |
| Expecting the inbound connector to work as soon as it's created | An OnPremises inbound connector can be created disabled | Plan for a Microsoft Support request with a business justification. Meanwhile, approved mail can go through Graph (`RELAY_TRANSPORT=graph`, [above](#approved-mail-over-graph-relay_transportgraph)) |
| A first Container Apps environment that won't provision a TCP listener | `Failed to provision revision` with no detail, three times | Try a fresh environment with Azure Monitor logs before debugging the app |

## What passed in the test tenant

30 Dec 2026, Exchange Online test tenant, test mailboxes only: this gateway, deployed from this repo with a private pack, in one automated run of six scenes. Mail was submitted the way Outlook submits it and routed by a transport rule; the recipients were in a second test tenant.

- Clean mail was checked and delivered to the recipient's Inbox in 12.8 s.
- Mail offering something of value was held and visible to a reviewer through the [officer API](officer-api.md).
- A held email released through the officer API was delivered to the recipient's Inbox in 6.6 s, DKIM passing.
- A held email returned with a reason produced a branded notice in the sender's Inbox in 7.6 s.
- A branded email with approved claims, safety text and approved images was delivered in 11.0 s.
- The same email with one changed image was held.

Before the gateway was deployed (28 Dec 2026), a diagnostic listener in its place showed Exchange Online connecting on port 25, validating the public certificate and negotiating TLS 1.3, and a `550 5.7.1 <text>` answer reaching the sender as the error line of a non-delivery report. How the gateway is handed to an Exchange team: [exchange-handoff.md](exchange-handoff.md).
