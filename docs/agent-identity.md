# The check as its own Entra agent identity (optional)

By default the gateway calls the decision model on Foundry with its user-assigned managed identity. Optionally, the check calls Foundry as its own [Microsoft Entra agent identity](https://learn.microsoft.com/entra/agent-id/agent-identities). Every model token then names the agent, Foundry's logs and the Entra sign-in log show which agent called, the agent has a sponsor, and it can be disabled on its own. Everything else stays on the managed identity: receiving mail, the hold store, the audit record, the events queue and fingerprint key, the certificate, the relay and the notices. Those are fixed code, not an agent.

Without the settings below, nothing changes: the gateway runs as a plain managed identity.

## How it works

| Part | What |
| --- | --- |
| Agent identity blueprint | One blueprint for the gateway app. Its only credential is a federated identity credential from the gateway's managed identity (`id-cmg-gateway`), so there is no secret. Every credential on a blueprint can act as each of its agents, so no other app is federated to it |
| Agent identity | The check's agent, created from that blueprint. It holds **Cognitive Services User** on the Foundry resource, an Azure role assigned to the agent identity itself ([Learn](https://learn.microsoft.com/entra/agent-id/agent-service-principals#key-differences): agent identities can hold Azure roles; blueprints can't). The gateway's managed identity then holds no role on Foundry |
| Auth SDK sidecar | A second container in `cmg-gateway`, the [Microsoft Entra SDK for Agent ID](https://learn.microsoft.com/entra/agent-id/microsoft-entra-sdk-for-agent-identities) (`mcr.microsoft.com/entra-sdk/auth-sidecar`), listening on `127.0.0.1:5000` only. It signs in as the blueprint with the managed identity and has one downstream profile, `foundry` (scope `https://cognitiveservices.azure.com/.default`, app-only). Only the app-only header endpoint takes an `AgentIdentity` override; the sidecar never calls an API itself |
| The gateway | `checker/agent_identity.py` asks the sidecar for the agent's header, `GET /AuthorizationHeaderUnauthenticated/foundry?AgentIdentity=<agent client ID>`, and the model clients use it until five minutes before it expires |
| Officer API | Its own managed identity, `id-cmg-officer`, not federated to the blueprint, so it can't act as the agent. With draft registration on it checks drafts with the model as itself |

The token Foundry receives has `azp` and `oid` of the agent identity and `xms_par_app_azp` of the blueprint ([token claims for agents](https://learn.microsoft.com/entra/agent-id/agent-token-claims)).

## Failing closed

No token from the sidecar is a model outage: the gateway answers `451`, sends nothing and holds nothing, and Exchange retries (`tests/test_agent_identity.py`). Disabling the agent identity, or its blueprint, stops new email the same way until it is enabled again. The sidecar has no platform health probe, because it listens on loopback only; a failure shows as `451`s with `agent_token foundry` spans in error ([observability.md](observability.md)).

## Setting it up

1. Create the blueprint, its principal and the federated credential from the gateway's managed identity, then the agent identity (Learn: [create a blueprint](https://learn.microsoft.com/entra/agent-id/create-blueprint), [create agent identities](https://learn.microsoft.com/entra/agent-id/create-delete-agent-identities)). Grant the blueprint and the agent no Graph or mail permission: the agent needs only the Azure role.
2. Set three values in the azd environment and provision:

   ```bash
   azd env set CHECK_AGENT_ID <agent identity client ID>
   azd env set CHECK_AGENT_PRINCIPAL_ID <agent identity object ID>
   azd env set AGENT_BLUEPRINT_ID <blueprint client ID>
   azd env set CHECK_AGENT_NAME <short name for telemetry>   # optional, default check-agent
   azd up
   ```

   Bicep adds the sidecar to `cmg-gateway`, sets `AGENT_ID_SIDECAR_URL` and `CHECK_AGENT_ID` on the gateway container, and assigns Cognitive Services User on Foundry to the agent identity instead of the gateway's identity.
3. An existing deployment keeps the gateway identity's Foundry role, because a deployment adds role assignments but doesn't remove them. Once a test email passes, remove it:

   ```bash
   az role assignment delete --assignee <gateway identity principal ID> --role "Cognitive Services User" --scope <Foundry resource ID>
   ```

4. Check: send a clean test email; in Application Insights, the `decide` span has an `agent_token foundry` child with the agent's ID; in the Entra sign-in log (service principal sign-ins), the agent signs in to Azure Cognitive Services with the blueprint as parent.

To turn it off, unset the three values and provision: the sidecar goes, and the role on Foundry goes back to the gateway's identity (remove the agent's by hand).
