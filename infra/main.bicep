// context-mail-gateway on Azure Container Apps, deployed with `azd up`.
//
// What it makes, in rg-context-mail-gateway (or AZURE_RESOURCE_GROUP):
// - a VNet whose app subnet has a Standard NAT gateway with a static IP, so
//   every message the gateway sends back to Exchange comes from one address
//   (the Exchange loop guard depends on it);
// - a Container Apps environment on that subnet, created after the NAT
//   gateway, with a Dedicated D4 workload profile. In tests, Consumption and an
//   environment that got its NAT gateway later both gave changing source IPs;
// - the gateway app with external TCP ingress on port 25;
// - a user-assigned identity for the gateway, used for the registry, Key Vault,
//   storage and Foundry, and another for the officer API. No keys anywhere;
// - optionally, the check as its own Entra agent identity (docs/agent-identity.md):
//   the Auth SDK sidecar in the gateway app, and the Foundry role on the agent;
// - Key Vault for the SMTP certificate, storage for held mail (blob and table),
//   a container registry and Log Analytics.
// And outside it: Cognitive Services User on the existing Foundry resource that
// hosts the decision model, for the gateway's identity or the check's agent.

targetScope = 'subscription'

@minLength(1)
@description('azd environment name, used in tags')
param environmentName string
param location string = 'eastus2'
@description('Set by azd. Not used: the deployer needs no data-plane rights')
#disable-next-line no-unused-params
param principalId string = ''
param resourceGroupName string = 'rg-context-mail-gateway'
@description('Set by azd after the first deploy. Empty means a placeholder image that listens on 2525')
param gatewayImage string = ''
@description('Resource group of the existing Foundry resource with the decision model deployment')
param foundryResourceGroup string
param foundryAccountName string
param decisionDeployment string = 'decision-1-1'
@description('pharma, finance, or a private pack image: oci://<registry>/<repository>:<tag> (checker/packsource.py)')
param pack string = 'pharma'
@description('Where checked mail goes back: <tenant-domain-prefix>.mail.protection.outlook.com. Empty keeps delivery in mock mode')
param relayHost string = ''
@description('Your Microsoft 365 tenant ID. When set, the gateway refuses mail stamped with any other tenant')
param allowedTenantId string = ''

// Bring your own certificate. Exchange needs a certificate from a public CA, for
// a name that is an accepted domain in the tenant: the outbound connector
// validates it, and the inbound connector identifies the gateway by it. Leave
// these empty for a self-signed certificate, which is for local or dev use only.
@description('Resource ID of an existing Key Vault that holds the SMTP certificate. Empty: self-signed')
param certificateVaultId string = ''
@description('Name of the secret (or certificate) in that vault')
param certificateSecretName string = ''
@description('The name on that certificate, for example <gateway-host>. Used in EHLO and as the TLS server name')
param smtpHostname string = ''

// Who may connect on TCP 25. Exchange Online's published SMTP ranges: service
// area Exchange, id 10, in https://endpoints.office.com (read 29 Dec 2026).
// infra/exo-smtp-ranges.sh prints the current list. Empty: open to the internet.
@description('Source ranges allowed to reach the gateway on port 25. Default: Exchange Online')
param allowedSmtpSourceRanges array = [
  '40.92.0.0/15'
  '40.107.0.0/16'
  '52.100.0.0/14'
  '104.47.0.0/17'
]

@description('Ask the connecting client for its TLS certificate and check it is Exchange Online: off, log (accept and log) or require')
@allowed([ 'off', 'log', 'require' ])
param exoClientCert string = 'log'
@description('Optional. HTTPS URL of the approved set\'s pointer, current.json, in Azure Blob Storage (docs/approved-set.md); empty: approved text from the pack.')
param approvedSetUrl string = ''
@description('Optional, with approvedSetUrl. Resource ID of the storage account that holds the approved set.')
param approvedSetStorageId string = ''
@description('Optional, with approvedSetUrl. The container that holds it.')
param approvedSetContainer string = 'gateway-approved-set'
@description('Name of the NAT gateway public IP (the gateway\'s fixed egress IP).')
param natPublicIpName string = 'pip-cmg-nat'
@description('true: a CanNotDelete lock on the gateway storage account (held mail, the audit record). Set STORAGE_DELETE_LOCK=false for a throwaway deployment.')
@allowed([ 'true', 'false' ])
param storageDeleteLock string = 'true'
@description('Optional. An address for alerts: the gateway answered 451, an audit record was not written, the decision model deployment answered 429. Empty: no alerts and no budget.')
param alertEmail string = ''
@description('With alertEmail: how often the two log alerts run.')
@allowed([ 'PT5M', 'PT15M' ])
param alertFrequency string = 'PT15M'
@description('With alertEmail: a monthly budget in USD on the gateway resource group, with notices at 80% spent and 100% forecast. 0: no budget.')
param budgetUsd string = '0'
@description('Share of traces the gateway and officer API keep, from 0 to 1 (docs/observability.md).')
param telemetrySampling string = '1.0'
@description('Days the Log Analytics workspace keeps the gateway logs (30 to 730).')
param logRetentionDays string = '30'
@description('Optional. A value for a workload tag on the resource group and every resource, for an inventory or cost report. Empty: no such tag.')
param workloadTag string = ''

@description('Officer API: client ID of its Entra app registration (infra/officer-app.sh). Empty: no officer API')
param officerApiClientId string = ''
@description('Set by azd for the officer service. Empty: the gateway image')
param officerImage string = ''
@description('Draft registration (docs/draft-registration.md): on or off.')
@allowed([ 'on', 'off' ])
param draftRegistration string = 'off'
@description('Events to a CRM (docs/events.md): on makes a queue and a Key Vault Premium fingerprint key for them.')
@allowed([ 'on', 'off' ])
param events string = 'off'
@description('With events on: the CRM identity\'s principal ID, which may read the queue and use the key. Empty: none.')
param eventsConsumerPrincipalId string = ''

@description('Optional (docs/agent-identity.md). Client ID of the check\'s Entra agent identity: with the two below, the gateway calls Foundry as that agent through the Auth SDK sidecar, and the role on Foundry goes to the agent, not the gateway\'s identity. Empty: the gateway\'s managed identity.')
param checkAgentId string = ''
@description('With checkAgentId: the agent identity\'s object ID, for its role on the Foundry resource.')
param checkAgentPrincipalId string = ''
@description('With checkAgentId: client ID of the agent identity blueprint federated to the gateway\'s managed identity.')
param agentBlueprintId string = ''
@description('With checkAgentId: a short name for the agent in telemetry.')
param checkAgentName string = 'check-agent'

@description('How a returned email reaches the rep: notice (a branded email from NOTICE_FROM) or ndr (550 and an Exchange bounce)')
@allowed([ 'notice', 'ndr' ])
param returnMode string = 'notice'
@description('Address the notices come from, for example compliance@<your-domain>, on an accepted domain. Empty: return by ndr')
param noticeFrom string = ''
@description('How notices are sent: smtp (the gateway relay to Exchange, no extra permission) or graph (sendMail as NOTICE_FROM, needs Mail.Send scoped to that mailbox)')
@allowed([ 'smtp', 'graph' ])
param noticeTransport string = 'smtp'
@description('How approved mail goes back to Exchange: smtp (the relay on 25 with the certificate, the documented add-on pattern) or graph (sendMail as the original sender with the X-CMG-Approved header; needs Mail.Send scoped to the senders and the secret cmg-approved-token in the gateway Key Vault)')
@allowed([ 'smtp', 'graph' ])
param relayTransport string = 'smtp'

var tags = union({ 'azd-env-name': environmentName, app: 'context-mail-gateway' }, empty(workloadTag) ? {} : { workload: workloadTag })

resource rg 'Microsoft.Resources/resourceGroups@2024-03-01' = {
  name: resourceGroupName
  location: location
  tags: tags
}

resource foundry 'Microsoft.CognitiveServices/accounts@2024-10-01' existing = {
  scope: resourceGroup(foundryResourceGroup)
  name: foundryAccountName
}

module gateway 'modules/gateway.bicep' = {
  scope: rg
  name: 'gateway'
  params: {
    location: location
    tags: tags
    logRetentionDays: int(logRetentionDays)
    telemetrySampling: telemetrySampling
    gatewayImage: gatewayImage
    foundryEndpoint: 'https://${foundryAccountName}.services.ai.azure.com'
    decisionDeployment: decisionDeployment
    pack: pack
    relayHost: relayHost
    allowedTenantId: allowedTenantId
    certificateVaultId: certificateVaultId
    certificateSecretName: certificateSecretName
    smtpHostname: smtpHostname
    returnMode: returnMode
    noticeFrom: noticeFrom
    noticeTransport: noticeTransport
    relayTransport: relayTransport
    allowedSmtpSourceRanges: allowedSmtpSourceRanges
    exoClientCert: exoClientCert
    approvedSetUrl: approvedSetUrl
    approvedSetStorageId: approvedSetStorageId
    natPublicIpName: natPublicIpName
    storageDeleteLock: storageDeleteLock
    officerApiClientId: officerApiClientId
    officerImage: officerImage
    draftRegistration: draftRegistration
    events: events
    eventsConsumerPrincipalId: eventsConsumerPrincipalId
    checkAgentId: agentOn ? checkAgentId : ''
    checkAgentName: checkAgentName
    agentBlueprintId: agentOn ? agentBlueprintId : ''
  }
}

// The check as its own agent identity needs all three values; with any missing, the gateway's identity calls Foundry.
var agentOn = !empty(checkAgentId) && !empty(checkAgentPrincipalId) && !empty(agentBlueprintId)
var officerOn = !empty(officerApiClientId)

var byoCert = !empty(certificateVaultId) && !empty(certificateSecretName)

var approvedSetStore = !empty(approvedSetStorageId)

module approvedSetAccess 'modules/approved-set-access.bicep' = if (approvedSetStore) {
  scope: resourceGroup(approvedSetStore ? split(approvedSetStorageId, '/')[2] : subscription().subscriptionId,
                       approvedSetStore ? split(approvedSetStorageId, '/')[4] : resourceGroupName)
  name: 'approved-set-access-${uniqueString(rg.id)}'
  params: {
    storageName: approvedSetStore ? last(split(approvedSetStorageId, '/')) : 'none'
    containerName: approvedSetContainer
    principalId: gateway.outputs.identityPrincipalId
  }
}

// The officer API checks registered drafts with the same approved set.
module officerApprovedSetAccess 'modules/approved-set-access.bicep' = if (approvedSetStore && officerOn && draftRegistration == 'on') {
  scope: resourceGroup(approvedSetStore ? split(approvedSetStorageId, '/')[2] : subscription().subscriptionId,
                       approvedSetStore ? split(approvedSetStorageId, '/')[4] : resourceGroupName)
  name: 'officer-approved-set-access-${uniqueString(rg.id)}'
  params: {
    storageName: approvedSetStore ? last(split(approvedSetStorageId, '/')) : 'none'
    containerName: approvedSetContainer
    principalId: gateway.outputs.officerIdentityPrincipalId
  }
}

module certAccess 'modules/cert-access.bicep' = if (byoCert) {
  scope: resourceGroup(byoCert ? split(certificateVaultId, '/')[2] : subscription().subscriptionId,
                       byoCert ? split(certificateVaultId, '/')[4] : resourceGroupName)
  name: 'cert-access-${uniqueString(rg.id)}'
  params: {
    vaultName: byoCert ? last(split(certificateVaultId, '/')) : 'none'
    secretName: certificateSecretName
    principalId: gateway.outputs.identityPrincipalId
  }
}

// A release relays with the same certificate as the client certificate.
module officerCertAccess 'modules/cert-access.bicep' = if (byoCert && officerOn) {
  scope: resourceGroup(byoCert ? split(certificateVaultId, '/')[2] : subscription().subscriptionId,
                       byoCert ? split(certificateVaultId, '/')[4] : resourceGroupName)
  name: 'officer-cert-access-${uniqueString(rg.id)}'
  params: {
    vaultName: byoCert ? last(split(certificateVaultId, '/')) : 'none'
    secretName: certificateSecretName
    principalId: gateway.outputs.officerIdentityPrincipalId
  }
}

var alertsOn = !empty(alertEmail)

module alerts 'modules/alerts.bicep' = if (alertsOn) {
  scope: rg
  name: 'alerts'
  params: {
    location: location
    tags: tags
    workspaceId: gateway.outputs.logsId
    alertEmail: alertEmail
    evaluationFrequency: alertFrequency
    budgetUsd: int(budgetUsd)
  }
}

module foundryAlert 'modules/foundry-alert.bicep' = if (alertsOn) {
  scope: resourceGroup(foundryResourceGroup)
  name: 'foundry-alert-${uniqueString(rg.id)}'
  params: {
    accountName: foundry.name
    deployment: decisionDeployment
    actionGroupId: alertsOn ? alerts!.outputs.actionGroupId : ''
    tags: tags
  }
}

// Who calls the decision model: the check's agent identity when set (docs/agent-identity.md), else
// the gateway's managed identity. Never both: the gateway's identity is then only the blueprint's
// credential and can't call Foundry as itself.
module foundryRole 'modules/foundry-role.bicep' = {
  scope: resourceGroup(foundryResourceGroup)
  name: 'foundry-role-${uniqueString(rg.id)}'
  params: {
    accountName: foundry.name
    principalId: agentOn ? checkAgentPrincipalId : gateway.outputs.identityPrincipalId
  }
}

// The officer API checks registered drafts (POST /api/drafts) with the model, as itself.
module officerFoundryRole 'modules/foundry-role.bicep' = if (officerOn && draftRegistration == 'on') {
  scope: resourceGroup(foundryResourceGroup)
  name: 'officer-foundry-role-${uniqueString(rg.id)}'
  params: {
    accountName: foundry.name
    principalId: gateway.outputs.officerIdentityPrincipalId
  }
}

output AZURE_RESOURCE_GROUP string = rg.name
output AZURE_CONTAINER_REGISTRY_ENDPOINT string = gateway.outputs.registryLoginServer
output GATEWAY_APP_NAME string = gateway.outputs.appName
output GATEWAY_FQDN string = gateway.outputs.fqdn
@description('The fixed egress IP. Exchange: -ExceptIfSenderIpRanges on the transport rule, and the inbound connector')
output GATEWAY_EGRESS_IP string = gateway.outputs.egressIp
output KEY_VAULT_NAME string = gateway.outputs.keyVaultName
@description('Application Insights: traces, metrics and logs of both apps (docs/observability.md)')
output APPLICATION_INSIGHTS_NAME string = gateway.outputs.appInsightsName
@description('true when the certificate comes from your own Key Vault secret; the postprovision hook then skips the self-signed one')
output CERT_IS_BYO bool = byoCert
output SMTP_HOSTNAME_IN_USE string = gateway.outputs.smtpHostname
output GATEWAY_IDENTITY_CLIENT_ID string = gateway.outputs.identityClientId
output GATEWAY_IDENTITY_PRINCIPAL_ID string = gateway.outputs.identityPrincipalId
output OFFICER_IDENTITY_PRINCIPAL_ID string = gateway.outputs.officerIdentityPrincipalId
@description('true when the check calls Foundry as its own agent identity (docs/agent-identity.md)')
output CHECK_AGENT_ON bool = agentOn
output HOLD_BLOB_URL string = gateway.outputs.holdBlobUrl
output WORKLOAD_PROFILE string = 'dedicated'
output CONTAINER_ENV_NAME string = gateway.outputs.environmentName
@description('The officer API base URL (docs/officer-api.md); empty without OFFICER_API_CLIENT_ID')
output OFFICER_API_URL string = gateway.outputs.officerUrl
// Events (docs/events.md): what a CRM needs for its private endpoints and its reader.
output EVENTS_QUEUE_URL string = gateway.outputs.eventsQueueUrl
output EVENTS_POISON_QUEUE_URL string = gateway.outputs.eventsPoisonQueueUrl
output EVENTS_FINGERPRINT_KEY string = gateway.outputs.eventsKeyId
output EVENTS_STORAGE_ID string = gateway.outputs.eventsStorageId
output EVENTS_VAULT_ID string = gateway.outputs.eventsVaultId
