// Cognitive Services User for one principal (the gateway, the check's agent or the officer API) on the Foundry resource
// that hosts the decision model. Scoped to that one resource.
param accountName string
param principalId string

resource account 'Microsoft.CognitiveServices/accounts@2024-10-01' existing = {
  name: accountName
}

var cognitiveServicesUser = 'a97b65f3-24c7-4388-baec-2e87135dc908'

resource role 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: account
  name: guid(account.id, principalId, cognitiveServicesUser)
  properties: {
    principalId: principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', cognitiveServicesUser)
  }
}
