// Opt-in, with the alerts: the decision model's deployment answered 429 (rate limited).
// The gateway retries inside CHECK_TIMEOUT and answers 451 after that.
param accountName string
param deployment string
param actionGroupId string
param tags object

resource account 'Microsoft.CognitiveServices/accounts@2024-10-01' existing = {
  name: accountName
}

resource rateLimited 'Microsoft.Insights/metricAlerts@2018-03-01' = {
  name: 'cmg-model-429-${deployment}'
  location: 'global'
  tags: tags
  properties: {
    description: 'The decision model deployment the gateway uses answered 429 at least once in five minutes.'
    severity: 3
    enabled: true
    scopes: [ account.id ]
    evaluationFrequency: 'PT5M'
    windowSize: 'PT5M'
    criteria: {
      'odata.type': 'Microsoft.Azure.Monitor.SingleResourceMultipleMetricCriteria'
      allOf: [
        {
          criterionType: 'StaticThresholdCriterion'
          name: 'requests-429'
          metricNamespace: 'Microsoft.CognitiveServices/accounts'
          metricName: 'ModelRequests'
          dimensions: [
            { name: 'ModelDeploymentName', operator: 'Include', values: [ deployment ] }
            { name: 'StatusCode', operator: 'Include', values: [ '429' ] }
          ]
          timeAggregation: 'Total'
          operator: 'GreaterThan'
          threshold: 0
        }
      ]
    }
    autoMitigate: true
    actions: [ { actionGroupId: actionGroupId } ]
  }
}
