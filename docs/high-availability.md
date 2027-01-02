# High availability: a blueprint, not a deployment

The reference deployment (`azd up`) runs in one region, in one zone, with one replica. That's enough for a proof of concept. This page is the design for production: two regions, no lost mail, and a clear answer to "what happens when it breaks". None of it is deployed by this repo.

The rule that drives every choice: **after the gateway answers 250, Exchange forgets the message.** So the gateway answers 250 only once the message is either relayed back to Exchange or written to durable storage. Anything else gets 451, and Exchange keeps the message and retries. A failure anywhere delays mail. It never sends mail unchecked and never loses it.

## The design

![Exchange Online sends to Traffic Manager, which routes to the gateway in region 1, with region 2 on standby. Each region has a gateway, a decision model and a NAT IP that relays back to Exchange; both gateways share one hold store](../images/two-regions.png)

```mermaid
flowchart LR
  subgraph EXO["Exchange Online"]
    R["Transport rule<br/>field group, external recipients<br/>except sender IP = NAT 1 or NAT 2"]
    OC["Outbound connector<br/>smart host gw.&lt;your-domain&gt;"]
    IC["Inbound connector<br/>TLS certificate gw.&lt;your-domain&gt;<br/>(an accepted domain)"]
    Q[("Exchange queue<br/>retries up to 24 h")]
  end
  TM{{"Traffic Manager<br/>priority routing<br/>TCP probe on 25"}}
  subgraph R1["Region 1 (primary)"]
    G1["Gateway<br/>Container Apps, Dedicated<br/>zone-redundant"]
    N1["NAT gateway<br/>fixed IP 1"]
    D1["Decision model<br/>deployment 1"]
  end
  subgraph R2["Region 2 (standby)"]
    G2["Gateway<br/>same image, same pack"]
    N2["NAT gateway<br/>fixed IP 2"]
    D2["Decision model<br/>deployment 2"]
  end
  S[("Hold store<br/>Blob + Table<br/>GZRS, read access in region 2")]
  R --> OC --> TM
  TM -->|"healthy"| G1
  TM -.->|"region 1 down"| G2
  G1 --> D1
  G2 --> D2
  G1 -. "429 or down" .-> D2
  G1 --> S
  G2 --> S
  G1 --> N1 --> IC
  G2 --> N2 --> IC
  OC -. "451 or no answer" .-> Q
```

## The parts

| Part | Design | Why |
| --- | --- | --- |
| Name Exchange connects to | One name, `gw.<your-domain>`, a CNAME to a Traffic Manager profile with **priority** routing: region 1 first, region 2 second | Front Door and Application Gateway carry HTTP only. Traffic Manager works at the DNS level, so "the connection can use any application protocol" ([Learn, Traffic Manager FAQ](https://learn.microsoft.com/azure/traffic-manager/traffic-manager-faqs)) |
| Health probe | Traffic Manager **TCP** monitoring on port 25. A SYN-ACK within the timeout counts as healthy ([Learn, endpoint monitoring](https://learn.microsoft.com/azure/traffic-manager/traffic-manager-monitoring)). 10 s interval, 1 tolerated failure, TTL 30 s | No HTTP endpoint needed. A gateway that can't reach its model still accepts TCP, so the probe doesn't catch that; the 451 path below does |
| Alternative to Traffic Manager | The Exchange outbound connector takes several smart hosts (`-SmartHosts` is multi-valued, [Learn, Set-OutboundConnector](https://learn.microsoft.com/powershell/module/exchangepowershell/set-outboundconnector)). List both regional names | Learn doesn't say how Exchange picks between them (order or spread). Test before relying on it. Each name needs its own certificate, or one certificate with both names |
| Certificate | One certificate for `gw.<your-domain>` (plus the regional names if you use two smart hosts), in a Key Vault per region. The gateway checks for a new version every 5 minutes and restarts to load it | The outbound connector validates the name (`-TlsSettings DomainValidation`), the inbound connector checks the same certificate on the return leg |
| Who can connect, per region | The same three checks in each region: the ingress allow-list from `allowedSmtpSourceRanges` (Exchange Online's published SMTP ranges, public Microsoft data from the Microsoft 365 IP address and URL web service, refreshed with `infra/exo-smtp-ranges.sh`), the tenant header, and `EXO_CLIENT_CERT=require` once the log shows Exchange's certificate as `valid` in that region. Both regions get the same parameter values from the same `azd` template | Traffic Manager hands out either region's name, so a region left open is the way in. Traffic Manager's TCP probe needs only the handshake, which the allow-list let through in our test (it acts at the first command); confirm that per region before going live. In the single-region test the allow-list cut outside clients off at their first command but didn't cover apps in the same environment ([exchange-handoff.md](exchange-handoff.md#who-can-connect)); the certificate check covers both |
| Fixed egress IP | A NAT gateway per region, each with its own static IP. **Both IPs** go on the transport rule's exception (`-ExceptIfSenderIpRanges`). The inbound connector trusts the certificate name, not IPs | The loop guard is the sender IP. If region 2's IP is missing, mail from region 2 loops back to the gateway. Container Apps supports only the Standard NAT SKU, which is zonal; for a zone-redundant return leg, send from the same image on Azure App Service (Linux containers, VNet integration) behind a StandardV2 NAT gateway ([port-25 test, option C](exchange-setup.md#port-25)) |
| Gateway | Container Apps, Dedicated workload profile, environment created after its NAT gateway, **zone-redundant** with at least 3 nodes and 3 replicas in the primary region; same in the standby region, scaled to 1 replica | Dedicated plus NAT is what gave a fixed IP in tests. Zone redundancy needs replicas spread over zones |
| Decision model | A deployment in each region's Foundry resource. On 429 or 5xx the gateway tries the other region's deployment within its time budget, then answers 451 | Microsoft-Decision-1.1 routes requests from a non-preferred region to a preferred one ([Learn](https://learn.microsoft.com/azure/foundry/foundry-models/how-to/use-foundry-models-microsoft-decision)); use Data Zone deployments in two different preferred regions so one regional outage doesn't take both |
| Held mail | **Shared durable storage**: raw message in Blob, state in a Table row (`gateway/holds.py`, `AzureHoldStore`), in a GZRS account with read access from region 2. The gateway writes both before it answers 250. If either write fails: 451 | Holds are the only state the gateway keeps. Once held, a message must survive the loss of a replica, a zone and a region |
| Last fallback | **451 and the Exchange queue.** If both regions are down, Exchange can't connect, or gets 451, and keeps the message queued. Exchange retries connector mail for up to 24 hours before it bounces it ([Learn, queued messages report](https://learn.microsoft.com/exchange/monitoring/mail-flow-reports/mfr-queued-messages-report)) | This is what makes the gateway safe to fail: a total outage delays field mail, it doesn't send it unchecked |
| Idempotent relay | Record each delivered Message-ID; a retry after a lost 250 doesn't send twice | Exchange retries after any 451 or a dropped connection, including after the relay already succeeded |

## Failure modes

| What fails | What happens | Mail lost? | Mail sent unchecked? |
| --- | --- | --- | --- |
| One replica | Exchange's connection drops; it retries and another replica answers | No | No |
| A zone in region 1 | Zone-redundant environment keeps serving from the other zones | No | No |
| Region 1 | Traffic Manager marks it unhealthy after about 20 s (10 s probe, 1 failure, plus 30 s DNS TTL), and Exchange connects to region 2 | No. Holds written in region 1 are in GZRS storage; if region 1's storage endpoint is down too, those holds wait for failover or recovery (see RPO) | No |
| Decision model in one region | Gateway tries the other region's deployment, then 451 | No | No |
| Decision model everywhere | 451 for everything that needs the model. Stage 0 holds (unreadable attachments, hidden text, injection) still work without it | No | No |
| Hold store write | 451; Exchange retries | No | No |
| Return leg (gateway to Exchange) | 451 on the original; Exchange retries | No | No |
| Both regions | Exchange queues, retries for up to 24 h, then bounces to the rep | Only after 24 h, as a bounce the rep sees | No |

## RTO and RPO

| | Target | How |
| --- | --- | --- |
| RTO for checking mail | About 1 minute: Traffic Manager detection plus DNS TTL | Region 2 runs warm (1 replica). Mail queued in Exchange meanwhile is delivered late, not lost |
| RTO for the officer's hold queue | Under 1 hour | Read access to the secondary storage region is immediate; a customer-managed account failover makes it writable, which is a manual decision |
| RPO for mail in flight | 0 | Nothing is acknowledged before it is relayed or stored; Exchange keeps everything else |
| RPO for held mail | Up to the storage geo-replication lag, typically under 15 minutes for GZRS | Holds written in the last minutes before a regional storage outage can be missing in region 2 until region 1 recovers. Microsoft's last sync time property shows the exact gap |

## What to monitor

| Signal | Where | Alert when |
| --- | --- | --- |
| 451 rate | Gateway logs (`check ... unavailable`, `relay failed`, `hold write failed`) | Above 1% of checks for 5 minutes |
| Exchange queue for the connector | Exchange admin center, queued messages report | Any message older than 30 minutes |
| Traffic Manager endpoint health | Traffic Manager metrics | Any endpoint degraded |
| Model latency, p95, and 429s | Gateway logs (`model_ms`), Foundry metrics | p95 above 2 s, or any sustained 429 |
| Held mail age | Hold table: pending rows by `received` | Oldest pending hold older than the review SLA (for example 4 business hours) |
| Egress IP | A daily synthetic message through each region, checked in message trace | Source IP not on the rule's exception |
| Certificate expiry | Key Vault | 30 days before expiry |
| Who connected | Gateway logs (`starttls {...}`, `status`) | Any status other than `valid` in `log` mode; any `554` after STARTTLS in `require` mode |
| Exchange's ranges | `infra/exo-smtp-ranges.sh` against `allowedSmtpSourceRanges` | Any difference |
| Return rate and hold rate by route | Check records (`outcome`, `route`) | A sudden change; it means a model, pack or user change |

## What is not covered

- Mail the gateway has relayed and Exchange then fails to deliver to the recipient. That is Exchange's normal NDR path.
- A rep who sends from a channel that isn't Exchange (a personal phone, a messaging app). The finance pack flags emails that move a conversation there; it can't see the other channel.
- Proof: none of this page has been tested. The deployed reference is one region. Test the failure table above, in order, before calling it production.
