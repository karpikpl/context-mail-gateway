// Everything in the gateway's own resource group. See ../main.bicep for why.
param location string
param tags object
@minValue(30)
@maxValue(730)
param logRetentionDays int = 30
param gatewayImage string
@description('Share of traces kept, from 0 to 1. Metrics and logs are not sampled.')
param telemetrySampling string = '1.0'
param foundryEndpoint string
param decisionDeployment string
param pack string
param relayHost string
param allowedTenantId string
param certificateVaultId string = ''
param certificateSecretName string = ''
param smtpHostname string = ''
param returnMode string = 'notice'
param noticeFrom string = ''
param noticeTransport string = 'smtp'
param relayTransport string = 'smtp'
param allowedSmtpSourceRanges array = []
param exoClientCert string = 'log'
@description('Days an audit record can\'t be changed or deleted. Created unlocked, which still blocks changes and deletes but can be shortened or removed; lock it once tested. Locking can\'t be undone, and the storage account then can\'t be deleted until the last record expires.')
param auditRetentionDays int = 365
@description('Optional. HTTPS URL of the approved set\'s pointer, current.json, in Azure Blob Storage (docs/approved-set.md). Empty: approved text from the pack.')
param approvedSetUrl string = ''
@description('Optional. Resource ID of the storage account that holds the approved set: the gateway reaches its blob service through a private endpoint in this network.')
param approvedSetStorageId string = ''
@description('Officer API (docs/officer-api.md): client ID of its Entra app registration. Empty: no officer API app')
param officerApiClientId string = ''
@description('Officer API image. Empty: the gateway image')
param officerImage string = ''
@description('Officer API: the Entra tenant whose tokens it accepts. Empty: this subscription\'s tenant')
param officerApiTenantId string = ''
@description('Draft registration (docs/draft-registration.md): on stores registered drafts in the `drafts` container and lets the officer API register them; off: every email is checked whole.')
@allowed([ 'on', 'off' ])
param draftRegistration string = 'off'
@description('Events to a CRM (docs/events.md): on makes this region\'s queue and the fingerprint key (modules/events.bicep).')
@allowed([ 'on', 'off' ])
param events string = 'off'
@description('With events on: the CRM identity\'s principal ID, given read access to the queue and the key. Empty: none.')
param eventsConsumerPrincipalId string = ''
@description('Days a registered draft stays valid. Its blob is deleted a day later by a lifecycle rule.')
param draftTtlDays int = 14
@description('Name of the NAT gateway public IP. Change it to move outbound mail to a new IP, for example when the old one is listed on a DNS blocklist: allocate the new IP, add it to Exchange first, then deploy.')
param natPublicIpName string = 'pip-cmg-nat'
@description('true: a CanNotDelete lock on the storage account that holds held mail and the audit record. Remove the lock before azd down.')
@allowed([ 'true', 'false' ])
param storageDeleteLock string = 'true'
@description('Optional (docs/agent-identity.md). Client ID of the check\'s Entra agent identity. With agentBlueprintId, the gateway calls Foundry as that agent through the Auth SDK sidecar. Empty: as the app\'s managed identity.')
param checkAgentId string = ''
@description('With checkAgentId: a short name for the agent in telemetry.')
param checkAgentName string = 'check-agent'
@description('With checkAgentId: client ID of the agent identity blueprint that the app\'s managed identity is federated to.')
param agentBlueprintId string = ''
@description('With checkAgentId: the Microsoft Entra SDK for Agent ID (Auth SDK sidecar) image.')
param agentSidecarImage string = 'mcr.microsoft.com/entra-sdk/auth-sidecar:1.1.3-azurelinux3.0-distroless'

param vnetPrefix string = '10.40.0.0/16'
param appSubnetPrefix string = '10.40.0.0/23'
param endpointSubnetPrefix string = '10.40.2.0/27'

var suffix = uniqueString(resourceGroup().id)
var appName = 'cmg-gateway'
// Until azd deploys the real image, a small public image listens on 2525 so the
// TCP probes pass and the first revision provisions.
var placeholderImage = 'mcr.microsoft.com/dotnet/samples:aspnetapp'
var usePlaceholder = empty(gatewayImage)

// Built-in role definition IDs.
var acrPull = '7f951dda-4ed3-4680-a7ca-43fe172d538d'
var kvSecretsUser = '4633458b-17de-408a-b874-0445c86b69e6'
var blobDataContributor = 'ba92f5b4-2d11-453d-a403-e96b0029c9fe'
var tableDataContributor = '0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3'
var monitoringMetricsPublisher = '3913510d-42f4-4e42-8a64-420c390055eb'

resource logs 'Microsoft.OperationalInsights/workspaces@2023-09-01' = {
  name: 'log-cmg-${suffix}'
  location: location
  tags: tags
  properties: { sku: { name: 'PerGB2018' }, retentionInDays: logRetentionDays }
}

resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-cmg-gateway'
  location: location
  tags: tags
}

// The officer API's own identity. It never shares the gateway's: with an agent identity
// (docs/agent-identity.md) the gateway's identity is the blueprint's credential, and the officer
// API must not be able to act as the check's agent. Its roles are below, each next to the gateway's.
var officerOn = !empty(officerApiClientId)
resource officerIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = if (officerOn) {
  name: 'id-cmg-officer'
  location: location
  tags: tags
}
var officerPrincipalId = officerOn ? officerIdentity!.properties.principalId : ''

// Traces, metrics and logs from both apps (gateway/telemetry.py, docs/observability.md), stored in
// the same workspace. Local authentication is off: the apps ingest with their identity, which has
// Monitoring Metrics Publisher on this resource only.
resource appInsights 'Microsoft.Insights/components@2020-02-02' = {
  name: 'appi-cmg-${suffix}'
  location: location
  tags: tags
  kind: 'web'
  properties: {
    Application_Type: 'web'
    WorkspaceResourceId: logs.id
    IngestionMode: 'LogAnalytics'
    DisableLocalAuth: true
  }
}

resource appInsightsPublisher 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: appInsights
  name: guid(appInsights.id, identity.id, monitoringMetricsPublisher)
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', monitoringMetricsPublisher)
  }
}

resource officerAppInsightsPublisher 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (officerOn) {
  scope: appInsights
  name: guid(appInsights.id, 'id-cmg-officer', monitoringMetricsPublisher)
  properties: {
    principalId: officerPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', monitoringMetricsPublisher)
  }
}

// ------------------------------------------------------------ network

resource natIp 'Microsoft.Network/publicIPAddresses@2024-05-01' = {
  name: natPublicIpName
  location: location
  tags: tags
  sku: { name: 'Standard' }
  properties: { publicIPAllocationMethod: 'Static' }
}

resource nat 'Microsoft.Network/natGateways@2024-05-01' = {
  name: 'nat-cmg'
  location: location
  tags: tags
  sku: { name: 'Standard' }
  properties: {
    publicIpAddresses: [ { id: natIp.id } ]
    idleTimeoutInMinutes: 10
  }
}

resource vnet 'Microsoft.Network/virtualNetworks@2024-05-01' = {
  name: 'vnet-cmg'
  location: location
  tags: tags
  properties: {
    addressSpace: { addressPrefixes: [ vnetPrefix ] }
    subnets: [
      {
        name: 'apps'
        properties: {
          addressPrefix: appSubnetPrefix
          // The NAT gateway is on the subnet before the environment exists.
          natGateway: { id: nat.id }
          delegations: [ { name: 'apps', properties: { serviceName: 'Microsoft.App/environments' } } ]
        }
      }
      {
        // Private endpoints for Key Vault and storage. Both have public
        // network access off, so the app reaches them only through here.
        name: 'endpoints'
        properties: { addressPrefix: endpointSubnetPrefix }
      }
    ]
  }
}

// ------------------------------------------------------------ private DNS

var zones = [ 'privatelink.vaultcore.azure.net', 'privatelink.blob.${environment().suffixes.storage}'
  'privatelink.table.${environment().suffixes.storage}' ]

resource dns 'Microsoft.Network/privateDnsZones@2020-06-01' = [for z in zones: {
  name: z
  location: 'global'
  tags: tags
}]

resource dnsLinks 'Microsoft.Network/privateDnsZones/virtualNetworkLinks@2020-06-01' = [for (z, i) in zones: {
  parent: dns[i]
  name: 'vnet-cmg'
  location: 'global'
  properties: { virtualNetwork: { id: vnet.id }, registrationEnabled: false }
}]

// ------------------------------------------------------------ events to a CRM

module eventsOut 'events.bicep' = if (events == 'on') {
  name: 'events'
  params: {
    location: location
    tags: tags
    suffix: suffix
    gatewayPrincipalId: identity.properties.principalId
    officerPrincipalId: officerPrincipalId
    endpointSubnetId: vnet.properties.subnets[1].id
    vaultDnsZoneId: dns[0].id
    vnetId: vnet.id
    consumerPrincipalId: eventsConsumerPrincipalId
  }
}

// ------------------------------------------------------------ registry, vault, storage

resource registry 'Microsoft.ContainerRegistry/registries@2023-07-01' = {
  name: 'acrcmg${suffix}'
  location: location
  tags: tags
  sku: { name: 'Basic' }
  properties: { adminUserEnabled: false }
}

resource registryPull 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: registry
  name: guid(registry.id, identity.id, acrPull)
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', acrPull)
  }
}

resource officerRegistryPull 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (officerOn) {
  scope: registry
  name: guid(registry.id, 'id-cmg-officer', acrPull)
  properties: {
    principalId: officerPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', acrPull)
  }
}

resource vault 'Microsoft.KeyVault/vaults@2023-07-01' = {
  name: 'kv-cmg-${suffix}'
  location: location
  tags: tags
  properties: {
    tenantId: subscription().tenantId
    sku: { family: 'A', name: 'standard' }
    enableRbacAuthorization: true
    enableSoftDelete: true
    softDeleteRetentionInDays: 7
    // Off: the app reads the certificate through the private endpoint, and the
    // postprovision hook writes it through Azure Resource Manager.
    publicNetworkAccess: 'Disabled'
  }
}

// Who read or changed a secret (the certificate, the approval token), in the gateway's workspace.
resource vaultLogs 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  scope: vault
  name: 'to-workspace'
  properties: {
    workspaceId: logs.id
    logs: [ { category: 'AuditEvent', enabled: true } ]
  }
}

resource vaultEndpoint 'Microsoft.Network/privateEndpoints@2024-05-01' = {
  name: 'pe-cmg-vault'
  location: location
  tags: tags
  properties: {
    subnet: { id: vnet.properties.subnets[1].id }
    privateLinkServiceConnections: [ { name: 'vault', properties: { privateLinkServiceId: vault.id, groupIds: [ 'vault' ] } } ]
  }
}

resource vaultEndpointDns 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups@2024-05-01' = {
  parent: vaultEndpoint
  name: 'default'
  properties: { privateDnsZoneConfigs: [ { name: 'vault', properties: { privateDnsZoneId: dns[0].id } } ] }
}

resource vaultSecretsUser 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: vault
  name: guid(vault.id, identity.id, kvSecretsUser)
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', kvSecretsUser)
  }
}

// The officer API reads this vault only for what a release needs: the self-signed certificate (no
// certificate of your own) or the approval token (Graph relay). Your own certificate: main.bicep.
var officerNeedsVault = officerOn && (!(!empty(certificateVaultId) && !empty(certificateSecretName)) || relayTransport == 'graph')
resource officerVaultSecretsUser 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (officerNeedsVault) {
  scope: vault
  name: guid(vault.id, 'id-cmg-officer', kvSecretsUser)
  properties: {
    principalId: officerPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', kvSecretsUser)
  }
}

resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' = {
  name: 'stcmg${suffix}'
  location: location
  tags: tags
  kind: 'StorageV2'
  sku: { name: 'Standard_ZRS' }
  properties: {
    allowSharedKeyAccess: false
    allowBlobPublicAccess: false
    minimumTlsVersion: 'TLS1_2'
    supportsHttpsTrafficOnly: true
    publicNetworkAccess: 'Disabled'
  }
}

resource storageEndpoints 'Microsoft.Network/privateEndpoints@2024-05-01' = [for (g, i) in [ 'blob', 'table' ]: {
  name: 'pe-cmg-${g}'
  location: location
  tags: tags
  properties: {
    subnet: { id: vnet.properties.subnets[1].id }
    privateLinkServiceConnections: [ { name: g, properties: { privateLinkServiceId: storage.id, groupIds: [ g ] } } ]
  }
}]

resource storageEndpointDns 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups@2024-05-01' = [for (g, i) in [ 'blob', 'table' ]: {
  parent: storageEndpoints[i]
  name: 'default'
  properties: { privateDnsZoneConfigs: [ { name: g, properties: { privateDnsZoneId: dns[i + 1].id } } ] }
}]

resource blobService 'Microsoft.Storage/storageAccounts/blobServices@2023-05-01' = {
  parent: storage
  name: 'default'
  properties: {
    // A deleted held email or container can be restored for 30 days.
    deleteRetentionPolicy: { enabled: true, days: 30 }
    containerDeleteRetentionPolicy: { enabled: true, days: 30 }
  }
}

// Held mail and the audit record live here: nobody deletes the account by accident.
resource storageLock 'Microsoft.Authorization/locks@2020-05-01' = if (storageDeleteLock == 'true') {
  scope: storage
  name: 'keep-held-mail-and-audit'
  properties: { level: 'CanNotDelete', notes: 'Held mail and the audit record. Remove this lock before azd down.' }
}

// Who read, wrote or deleted a blob (held mail, audit records), in the gateway's workspace.
resource blobLogs 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  scope: blobService
  name: 'to-workspace'
  properties: {
    workspaceId: logs.id
    logs: [
      { category: 'StorageRead', enabled: true }
      { category: 'StorageWrite', enabled: true }
      { category: 'StorageDelete', enabled: true }
    ]
  }
}

resource holdsContainer 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: blobService
  name: 'holds'
  properties: { publicAccess: 'None' }
}

// One JSON record per checked email and per reviewer decision (gateway/audit.py), write-once.
resource auditContainer 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: blobService
  name: 'audit'
  properties: { publicAccess: 'None' }
}

resource auditImmutability 'Microsoft.Storage/storageAccounts/blobServices/containers/immutabilityPolicies@2023-05-01' = {
  parent: auditContainer
  name: 'default'
  properties: {
    immutabilityPeriodSinceCreationInDays: auditRetentionDays
    allowProtectedAppendWrites: false
  }
}

// Registered drafts (gateway/drafts.py): hashes and scores, no email text. Deleted a day after they expire.
resource draftsContainer 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = if (draftRegistration == 'on') {
  parent: blobService
  name: 'drafts'
  properties: { publicAccess: 'None' }
}

resource draftsLifecycle 'Microsoft.Storage/storageAccounts/managementPolicies@2023-05-01' = if (draftRegistration == 'on') {
  parent: storage
  name: 'default'
  properties: {
    policy: {
      rules: [
        {
          name: 'expire-registered-drafts'
          enabled: true
          type: 'Lifecycle'
          definition: {
            filters: { blobTypes: [ 'blockBlob' ], prefixMatch: [ 'drafts/' ] }
            actions: { baseBlob: { delete: { daysAfterCreationGreaterThan: draftTtlDays + 1 } } }
          }
        }
      ]
    }
  }
}

resource tableService 'Microsoft.Storage/storageAccounts/tableServices@2023-05-01' = {
  parent: storage
  name: 'default'
}

resource holdsTable 'Microsoft.Storage/storageAccounts/tableServices/tables@2023-05-01' = {
  parent: tableService
  name: 'holds'
}

resource holdsBlobRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: storage
  name: guid(storage.id, identity.id, blobDataContributor)
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', blobDataContributor)
  }
}

resource holdsTableRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: storage
  name: guid(storage.id, identity.id, tableDataContributor)
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', tableDataContributor)
  }
}

// The officer API lists, releases and returns held mail, writes reviewer decisions to the audit
// record, writes notices for the gateway's notice worker, and registers drafts: the same store.
resource officerBlobRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (officerOn) {
  scope: storage
  name: guid(storage.id, 'id-cmg-officer', blobDataContributor)
  properties: {
    principalId: officerPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', blobDataContributor)
  }
}

resource officerTableRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (officerOn) {
  scope: storage
  name: guid(storage.id, 'id-cmg-officer', tableDataContributor)
  properties: {
    principalId: officerPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', tableDataContributor)
  }
}

// ------------------------------------------------------------ Container Apps

resource env 'Microsoft.App/managedEnvironments@2024-03-01' = {
  name: 'cae-cmg'
  location: location
  tags: tags
  properties: {
    // Azure Monitor plus a diagnostic setting. The legacy Log Analytics
    // destination returned no app logs in our tests.
    appLogsConfiguration: { destination: 'azure-monitor' }
    vnetConfiguration: {
      infrastructureSubnetId: vnet.properties.subnets[0].id
      internal: false
    }
    workloadProfiles: [
      { name: 'Consumption', workloadProfileType: 'Consumption' }
      { name: 'dedicated', workloadProfileType: 'D4', minimumCount: 1, maximumCount: 1 }
    ]
    // One region, one zone for the reference deployment. docs/high-availability.md
    // has the two-region design.
    zoneRedundant: false
  }
}

resource envLogs 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  scope: env
  name: 'to-workspace'
  properties: {
    workspaceId: logs.id
    logAnalyticsDestinationType: 'Dedicated'
    logs: [
      { category: 'ContainerAppConsoleLogs', enabled: true }
      { category: 'ContainerAppSystemLogs', enabled: true }
    ]
  }
}

var fqdn = '${appName}.${env.properties.defaultDomain}'
var byoCert = !empty(certificateVaultId) && !empty(certificateSecretName)
var certVaultName = byoCert ? last(split(certificateVaultId, '/')) : vault.name
var certSecretUri = byoCert
  ? 'https://${certVaultName}${environment().suffixes.keyvaultDns}/secrets/${certificateSecretName}'
  : '${vault.properties.vaultUri}secrets/smtp-cert'
var hostName = empty(smtpHostname) ? fqdn : smtpHostname

// The certificate's vault has public network access off too, so the gateway
// reaches it through its own private endpoint, registered in the same zone.
resource certVaultEndpoint 'Microsoft.Network/privateEndpoints@2024-05-01' = if (byoCert) {
  name: 'pe-cmg-cert-vault'
  location: location
  tags: tags
  properties: {
    subnet: { id: vnet.properties.subnets[1].id }
    privateLinkServiceConnections: [ { name: 'cert-vault', properties: { privateLinkServiceId: certificateVaultId, groupIds: [ 'vault' ] } } ]
  }
}

resource certVaultEndpointDns 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups@2024-05-01' = if (byoCert) {
  parent: certVaultEndpoint
  name: 'default'
  properties: { privateDnsZoneConfigs: [ { name: 'vault', properties: { privateDnsZoneId: dns[0].id } } ] }
}

// The approved set's store has public network access off: the gateway reaches its blob service
// through its own private endpoint, registered in the blob zone above.
resource approvedSetEndpoint 'Microsoft.Network/privateEndpoints@2024-05-01' = if (!empty(approvedSetStorageId)) {
  name: 'pe-cmg-approved-set'
  location: location
  tags: tags
  properties: {
    subnet: { id: vnet.properties.subnets[1].id }
    privateLinkServiceConnections: [ { name: 'approved-set', properties: { privateLinkServiceId: approvedSetStorageId, groupIds: [ 'blob' ] } } ]
  }
}

resource approvedSetEndpointDns 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups@2024-05-01' = if (!empty(approvedSetStorageId)) {
  parent: approvedSetEndpoint
  name: 'default'
  properties: { privateDnsZoneConfigs: [ { name: 'blob', properties: { privateDnsZoneId: dns[1].id } } ] }
}

var settings = concat([
  { name: 'LISTEN_PORT', value: '2525' }
  { name: 'GATEWAY_HOSTNAME', value: hostName }
  { name: 'MODEL', value: 'decision' }
  { name: 'FOUNDRY_ENDPOINT', value: foundryEndpoint }
  { name: 'DECISION_DEPLOYMENT', value: decisionDeployment }
  { name: 'PACK', value: pack }
  { name: 'HOLD_STORE', value: 'azure' }
  { name: 'HOLD_BLOB_URL', value: storage.properties.primaryEndpoints.blob }
  { name: 'HOLD_TABLE_URL', value: storage.properties.primaryEndpoints.table }
  { name: 'TLS_CERT_SECRET_URI', value: certSecretUri }
  { name: 'DELIVERY', value: empty(relayHost) ? 'mock' : 'smtp' }
  { name: 'RELAY_HOST', value: relayHost }
  { name: 'RETURN_MODE', value: returnMode }
  { name: 'NOTICE_FROM', value: noticeFrom }
  { name: 'NOTICE_TRANSPORT', value: noticeTransport }
  { name: 'RELAY_TRANSPORT', value: relayTransport }
  // Graph relay only: the X-CMG-Approved value, read with the app's identity
  // (Key Vault Secrets User on this vault), never in the app's settings.
  { name: 'APPROVED_TOKEN_SECRET_URI', value: '${vault.properties.vaultUri}secrets/cmg-approved-token' }
  { name: 'EXO_CLIENT_CERT', value: exoClientCert }
  // Telemetry is on because this is set (TELEMETRY=off turns it off). Not a secret: local auth is off.
  { name: 'APPLICATIONINSIGHTS_CONNECTION_STRING', value: appInsights.properties.ConnectionString }
  { name: 'TELEMETRY_SAMPLING', value: telemetrySampling }
], draftRegistration == 'on' ? [
  { name: 'DRAFT_STORE', value: 'azure' }
  { name: 'DRAFT_TTL_DAYS', value: string(draftTtlDays) }
] : [], events == 'on' ? [
  { name: 'EVENTS_QUEUE_URL', value: eventsOut!.outputs.queueUrl }
  { name: 'EVENTS_FINGERPRINT_KEY', value: eventsOut!.outputs.keyId }
] : [], empty(allowedTenantId) ? [] : [
  { name: 'ALLOWED_TENANT_ID', value: allowedTenantId }
], empty(approvedSetUrl) ? [] : [
  // Read with the app's identity (Storage Blob Data Reader on that container, approved-set-access.bicep).
  { name: 'APPROVED_SET_URL', value: approvedSetUrl }
], usePlaceholder ? [
  { name: 'ASPNETCORE_HTTP_PORTS', value: '2525' }
] : [])

// The check as its own agent identity (docs/agent-identity.md): the Auth SDK sidecar in the same
// replica, on 127.0.0.1:5000 only, signed in as the blueprint with this app's managed identity (the
// blueprint's federated credential; no secret). It hands the gateway an app-only header for the one
// agent, for Foundry only; every other sidecar endpoint keeps overrides off.
var agentOn = !empty(checkAgentId) && !empty(agentBlueprintId)
var agentSettings = agentOn ? [
  { name: 'AGENT_ID_SIDECAR_URL', value: 'http://127.0.0.1:5000' }
  { name: 'CHECK_AGENT_ID', value: checkAgentId }
  { name: 'CHECK_AGENT_NAME', value: checkAgentName }
] : []
var sidecar = {
  name: 'entra-sidecar'
  image: agentSidecarImage
  env: [
    { name: 'ASPNETCORE_URLS', value: 'http://127.0.0.1:5000' }
    { name: 'AzureAd__Instance', value: environment().authentication.loginEndpoint }
    { name: 'AzureAd__TenantId', value: subscription().tenantId }
    { name: 'AzureAd__ClientId', value: agentBlueprintId }
    { name: 'AzureAd__ClientCredentials__0__SourceType', value: 'SignedAssertionFromManagedIdentity' }
    { name: 'AzureAd__ClientCredentials__0__ManagedIdentityClientId', value: identity.properties.clientId }
    { name: 'DownstreamApis__foundry__BaseUrl', value: foundryEndpoint }
    { name: 'DownstreamApis__foundry__Scopes__0', value: 'https://cognitiveservices.azure.com/.default' }
    { name: 'DownstreamApis__foundry__RequestAppToken', value: 'true' }
    { name: 'Sidecar__AllowOverrides__GetAuthorizationHeaderUnauthenticated', value: 'true' }
    { name: 'Sidecar__AllowOverrides__GetAuthorizationHeader', value: 'false' }
    { name: 'Sidecar__AllowOverrides__CallDownstreamApi', value: 'false' }
    { name: 'Sidecar__AllowOverrides__CallDownstreamApiUnauthenticated', value: 'false' }
  ]
  resources: { cpu: json('0.25'), memory: '0.5Gi' }
}

resource app 'Microsoft.App/containerApps@2024-03-01' = {
  name: appName
  location: location
  tags: union(tags, { 'azd-service-name': 'gateway' })
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${identity.id}': {} }
  }
  properties: {
    environmentId: env.id
    workloadProfileName: 'dedicated'
    configuration: {
      activeRevisionsMode: 'Single'
      ingress: {
        external: true
        transport: 'tcp'
        exposedPort: 25
        targetPort: 2525
        // Only Exchange Online may connect. The tenant header check and the
        // client certificate check (EXO_CLIENT_CERT) sit behind this.
        ipSecurityRestrictions: [for (r, i) in allowedSmtpSourceRanges: {
          name: 'exo-${i + 1}'
          description: 'Exchange Online SMTP (endpoints.office.com id 10)'
          ipAddressRange: r
          action: 'Allow'
        }]
      }
      registries: [ { server: registry.properties.loginServer, identity: identity.id } ]
    }
    template: {
      containers: concat([
        {
          name: 'gateway'
          image: usePlaceholder ? placeholderImage : gatewayImage
          env: concat(settings, [
            { name: 'AZURE_CLIENT_ID', value: identity.properties.clientId }
            { name: 'OTEL_SERVICE_NAME', value: appName }
          ], usePlaceholder ? [] : agentSettings)
          probes: [
            { type: 'Startup', tcpSocket: { port: 2525 }, periodSeconds: 2, failureThreshold: 60 }
            { type: 'Liveness', tcpSocket: { port: 2525 }, periodSeconds: 10 }
            { type: 'Readiness', tcpSocket: { port: 2525 }, periodSeconds: 5 }
          ]
          resources: { cpu: json('1.0'), memory: '2Gi' }
        }
      ], agentOn && !usePlaceholder ? [ sidecar ] : [])
      scale: { minReplicas: 1, maxReplicas: 2 }
    }
  }
  dependsOn: [ envLogs, appInsightsPublisher, registryPull, vaultSecretsUser, holdsBlobRole, holdsTableRole, vaultEndpointDns, storageEndpointDns, dnsLinks ]
}

// ------------------------------------------------------------ officer API

// The review screen's API over the same hold store. Same image and settings as
// the gateway, its own identity (id-cmg-officer), on the same Dedicated profile: a
// release relays to Exchange, so it must leave by the fixed egress IP like approved mail.
var officerSettings = concat(settings, [
  { name: 'AZURE_CLIENT_ID', value: officerOn ? officerIdentity!.properties.clientId : '' }
  { name: 'OFFICER_API_PORT', value: '8080' }
  { name: 'OFFICER_API_TENANT_ID', value: empty(officerApiTenantId) ? subscription().tenantId : officerApiTenantId }
  { name: 'OFFICER_API_AUDIENCE', value: 'api://${officerApiClientId},${officerApiClientId}' }
  { name: 'OTEL_SERVICE_NAME', value: 'cmg-officer' }
])

resource officer 'Microsoft.App/containerApps@2024-03-01' = if (officerOn) {
  name: 'cmg-officer'
  location: location
  tags: union(tags, { 'azd-service-name': 'officer' })
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${officerIdentity.id}': {} }
  }
  properties: {
    environmentId: env.id
    workloadProfileName: 'dedicated'
    configuration: {
      activeRevisionsMode: 'Single'
      ingress: {
        external: true
        transport: 'http'
        targetPort: 8080
        allowInsecure: false
      }
      registries: [ { server: registry.properties.loginServer, identity: officerIdentity.id } ]
    }
    template: {
      containers: [
        {
          name: 'officer'
          image: usePlaceholder ? placeholderImage : (empty(officerImage) ? gatewayImage : officerImage)
          command: usePlaceholder ? [] : [ '/app/.venv/bin/python', '-m', 'gateway.officer' ]
          env: usePlaceholder ? [ { name: 'ASPNETCORE_HTTP_PORTS', value: '8080' } ] : officerSettings
          probes: [
            { type: 'Startup', tcpSocket: { port: 8080 }, periodSeconds: 2, failureThreshold: 60 }
            { type: 'Liveness', tcpSocket: { port: 8080 }, periodSeconds: 10 }
            // /healthz answers 200 only when the hold store is reachable, so a replica that
            // can't list holds gets no requests. The placeholder image has no /healthz.
            usePlaceholder
              ? { type: 'Readiness', tcpSocket: { port: 8080 }, periodSeconds: 10 }
              : { type: 'Readiness', httpGet: { path: '/healthz', port: 8080 }, periodSeconds: 15, timeoutSeconds: 5 }
          ]
          resources: { cpu: json('0.5'), memory: '1Gi' }
        }
      ]
      scale: { minReplicas: 1, maxReplicas: 1 }
    }
  }
  dependsOn: [ app, officerRegistryPull, officerAppInsightsPublisher, officerVaultSecretsUser, officerBlobRole, officerTableRole ]
}

output appName string = app.name
output logsId string = logs.id
output appInsightsName string = appInsights.name
output officerUrl string = officerOn ? 'https://${officer!.properties.configuration.ingress.fqdn}' : ''
output officerAppName string = officerOn ? officer.name : ''
output fqdn string = app.properties.configuration.ingress.fqdn
output egressIp string = natIp.properties.ipAddress
output identityPrincipalId string = identity.properties.principalId
output registryLoginServer string = registry.properties.loginServer
output keyVaultName string = vault.name
output eventsQueueUrl string = events == 'on' ? eventsOut!.outputs.queueUrl : ''
output eventsPoisonQueueUrl string = events == 'on' ? eventsOut!.outputs.poisonQueueUrl : ''
output eventsKeyId string = events == 'on' ? eventsOut!.outputs.keyId : ''
output eventsStorageId string = events == 'on' ? eventsOut!.outputs.storageId : ''
output eventsVaultId string = events == 'on' ? eventsOut!.outputs.vaultId : ''
output holdBlobUrl string = storage.properties.primaryEndpoints.blob
output environmentName string = env.name
output smtpHostname string = hostName
output identityClientId string = identity.properties.clientId
output officerIdentityPrincipalId string = officerPrincipalId
output officerIdentityClientId string = officerOn ? officerIdentity!.properties.clientId : ''
