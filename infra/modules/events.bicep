// Events to a CRM (docs/events.md): this region's queue and the fingerprint key.
//
// - A zone-redundant storage account with one queue for events and one for the CRM's poison messages.
//   Shared-key access and public network access are off; the gateway writes through a private endpoint
//   with its identity (Storage Queue Data Message Sender on the events queue only).
// - A Key Vault Premium vault with one oct-HSM 256-bit key, for sign and verify (HS256) only. The key
//   never leaves the vault. The gateway may sign with it (Key Vault Crypto User on that key only).
// - The officer API's own identity, when given: the same two roles as the gateway.
// - The CRM's identity, when given: Message Processor on the events queue, Message Sender on the poison
//   queue, Crypto User on the key. The CRM makes its own private endpoints into its network.
param location string
param tags object
param suffix string
param gatewayPrincipalId string
@description('Optional. The officer API identity\'s principal ID: it sends events for reviewer decisions. Empty: no officer API')
param officerPrincipalId string = ''
@description('Subnet for the private endpoints')
param endpointSubnetId string
@description('The gateway network\'s privatelink.vaultcore.azure.net zone')
param vaultDnsZoneId string
param vnetId string
@description('Optional. The CRM identity\'s principal ID. Empty: only the gateway gets access')
param consumerPrincipalId string = ''

var queueSender = 'c6a89b2d-59bc-44d0-9896-0f6e12d7b80a'
var queueProcessor = '8a0f0c08-91a1-4084-bc3d-661d67233fed'
var cryptoUser = '12338af0-0e69-4776-bea7-57ae8d297424'

resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' = {
  name: 'stcmgev${suffix}'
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
    networkAcls: { defaultAction: 'Deny', bypass: 'None' }
  }
}

resource queueService 'Microsoft.Storage/storageAccounts/queueServices@2023-05-01' = {
  parent: storage
  name: 'default'
}

resource eventsQueue 'Microsoft.Storage/storageAccounts/queueServices/queues@2023-05-01' = {
  parent: queueService
  name: 'cmg-events'
}

resource poisonQueue 'Microsoft.Storage/storageAccounts/queueServices/queues@2023-05-01' = {
  parent: queueService
  name: 'cmg-events-poison'
}

resource queueDns 'Microsoft.Network/privateDnsZones@2020-06-01' = {
  name: 'privatelink.queue.${environment().suffixes.storage}'
  location: 'global'
  tags: tags
}

resource queueDnsLink 'Microsoft.Network/privateDnsZones/virtualNetworkLinks@2020-06-01' = {
  parent: queueDns
  name: 'vnet-cmg'
  location: 'global'
  properties: { virtualNetwork: { id: vnetId }, registrationEnabled: false }
}

resource queueEndpoint 'Microsoft.Network/privateEndpoints@2024-05-01' = {
  name: 'pe-cmg-events-queue'
  location: location
  tags: tags
  properties: {
    subnet: { id: endpointSubnetId }
    privateLinkServiceConnections: [ { name: 'queue', properties: { privateLinkServiceId: storage.id, groupIds: [ 'queue' ] } } ]
  }
}

resource queueEndpointDns 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups@2024-05-01' = {
  parent: queueEndpoint
  name: 'default'
  properties: { privateDnsZoneConfigs: [ { name: 'queue', properties: { privateDnsZoneId: queueDns.id } } ] }
}

resource vault 'Microsoft.KeyVault/vaults@2023-07-01' = {
  name: 'kv-cmgfp-${suffix}'
  location: location
  tags: tags
  properties: {
    tenantId: subscription().tenantId
    // Premium: oct-HSM keys, and so HMAC (HS256) in the HSM, are Premium only.
    sku: { family: 'A', name: 'premium' }
    enableRbacAuthorization: true
    enableSoftDelete: true
    softDeleteRetentionInDays: 7
    publicNetworkAccess: 'Disabled'
  }
}

// Made through Azure Resource Manager, so the deployer needs no data-plane role and no network path.
resource key 'Microsoft.KeyVault/vaults/keys@2023-07-01' = {
  parent: vault
  name: 'address-fingerprint'
  properties: {
    kty: 'oct-HSM'
    keySize: 256
    keyOps: [ 'sign', 'verify' ]
    attributes: { enabled: true, exportable: false }
  }
}

resource vaultEndpoint 'Microsoft.Network/privateEndpoints@2024-05-01' = {
  name: 'pe-cmg-fingerprint-vault'
  location: location
  tags: tags
  properties: {
    subnet: { id: endpointSubnetId }
    privateLinkServiceConnections: [ { name: 'vault', properties: { privateLinkServiceId: vault.id, groupIds: [ 'vault' ] } } ]
  }
}

resource vaultEndpointDns 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups@2024-05-01' = {
  parent: vaultEndpoint
  name: 'default'
  properties: { privateDnsZoneConfigs: [ { name: 'vault', properties: { privateDnsZoneId: vaultDnsZoneId } } ] }
}

resource gatewaySends 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: eventsQueue
  name: guid(eventsQueue.id, gatewayPrincipalId, queueSender)
  properties: { principalId: gatewayPrincipalId, principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', queueSender) }
}

resource gatewaySigns 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: key
  name: guid(key.id, gatewayPrincipalId, cryptoUser)
  properties: { principalId: gatewayPrincipalId, principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', cryptoUser) }
}

resource officerSends 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(officerPrincipalId)) {
  scope: eventsQueue
  name: guid(eventsQueue.id, 'id-cmg-officer', queueSender)
  properties: { principalId: officerPrincipalId, principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', queueSender) }
}

resource officerSigns 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(officerPrincipalId)) {
  scope: key
  name: guid(key.id, 'id-cmg-officer', cryptoUser)
  properties: { principalId: officerPrincipalId, principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', cryptoUser) }
}

resource consumerReads 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(consumerPrincipalId)) {
  scope: eventsQueue
  name: guid(eventsQueue.id, consumerPrincipalId, queueProcessor)
  properties: { principalId: consumerPrincipalId, principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', queueProcessor) }
}

resource consumerPoison 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(consumerPrincipalId)) {
  scope: poisonQueue
  name: guid(poisonQueue.id, consumerPrincipalId, queueSender)
  properties: { principalId: consumerPrincipalId, principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', queueSender) }
}

resource consumerSigns 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(consumerPrincipalId)) {
  scope: key
  name: guid(key.id, consumerPrincipalId, cryptoUser)
  properties: { principalId: consumerPrincipalId, principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', cryptoUser) }
}

output queueUrl string = '${storage.properties.primaryEndpoints.queue}${eventsQueue.name}'
output poisonQueueUrl string = '${storage.properties.primaryEndpoints.queue}${poisonQueue.name}'
output keyId string = key.properties.keyUriWithVersion
output storageId string = storage.id
output vaultId string = vault.id
