// Opt-in: alerts on the gateway's own log lines, and a budget on its resource group.
// Created only when ALERT_EMAIL is set. The queries read ContainerAppConsoleLogs in the
// gateway's workspace and match the log lines of gateway/server.py and gateway/officer.py.
param location string
param tags object
param workspaceId string
param alertEmail string
@description('How often the log alerts run, and the cost: about USD 1.50 a month per rule at PT5M, 0.50 at PT15M (list prices).')
@allowed([ 'PT5M', 'PT15M' ])
param evaluationFrequency string = 'PT15M'
@description('Monthly budget for this resource group in USD. 0: no budget.')
param budgetUsd int = 0
param budgetStart string = utcNow('yyyy-MM-01')

resource actionGroup 'Microsoft.Insights/actionGroups@2023-01-01' = {
  name: 'ag-cmg'
  location: 'global'
  tags: tags
  properties: {
    groupShortName: 'cmg'
    enabled: true
    emailReceivers: [ { name: 'operator', emailAddress: alertEmail, useCommonAlertSchema: true } ]
  }
}

// Every path that answers 451: Exchange keeps the email and retries, so each line is a delayed email.
var tempfailQuery = '''
ContainerAppConsoleLogs
| where ContainerAppName == 'cmg-gateway'
| where Log has_any ('unavailable', 'failed', 'smtp session error')
| extend cause = case(
    Log matches regex @'WARNING check [0-9a-f-]{36} unavailable', 'check unavailable',
    Log matches regex @'ERROR check [0-9a-f-]{36} failed', 'check failed',
    Log has 'audit write failed for', 'audit write failed',
    Log has 'relay failed for', 'relay failed',
    Log has 'notice write failed for', 'notice write failed',
    Log has 'hold write failed for', 'hold write failed',
    Log has 'ERROR smtp session error', 'smtp session error',
    '')
| where cause != ''
| project TimeGenerated, cause, check_id = extract(@'([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})', 1, Log)
'''

// The audit record could not be written: for a check (the email got 451) or for a reviewer's decision.
var auditQuery = '''
ContainerAppConsoleLogs
| where ContainerAppName in ('cmg-gateway', 'cmg-officer')
| where Log has 'audit write failed for' or Log has 'audit record not written for hold'
| project TimeGenerated, app = ContainerAppName, id = extract(@'([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|hold [A-Za-z0-9_-]+)', 1, Log)
'''

// Events the CRM will never get: given up after EVENTS_RETRY_HOURS, refused by the queue, or pushed out
// of a full memory queue (gateway/events.py). The email itself was not affected.
var eventsQuery = '''
AppMetrics
| where Name == "gateway.events" and tostring(Properties["result"]) in ("dropped", "refused") and Sum > 0
| project TimeGenerated, AppRoleName, result = tostring(Properties["result"]), Sum
'''

var rules = [
  { name: 'cmg-gateway-451', severity: 2, query: tempfailQuery
    description: 'The gateway answered 451 for at least one email. Exchange keeps it and retries.' }
  { name: 'cmg-audit-write-failed', severity: 1, query: auditQuery
    description: 'An audit record could not be written, for a checked email or for a reviewer decision.' }
  { name: 'cmg-events-dropped', severity: 2, query: eventsQuery
    description: 'At least one event to the CRM was dropped. Mail was not affected; the audit record has the check.' }
]

resource logAlerts 'Microsoft.Insights/scheduledQueryRules@2023-03-15-preview' = [for r in rules: {
  name: r.name
  location: location
  tags: tags
  kind: 'LogAlert'
  properties: {
    displayName: r.name
    description: r.description
    severity: r.severity
    enabled: true
    scopes: [ workspaceId ]
    evaluationFrequency: evaluationFrequency
    windowSize: 'PT15M'
    criteria: {
      allOf: [
        {
          query: r.query
          timeAggregation: 'Count'
          operator: 'GreaterThan'
          threshold: 0
          failingPeriods: { numberOfEvaluationPeriods: 1, minFailingPeriodsToAlert: 1 }
        }
      ]
    }
    autoMitigate: true
    actions: { actionGroups: [ actionGroup.id ] }
  }
}]

resource budget 'Microsoft.Consumption/budgets@2023-11-01' = if (budgetUsd > 0) {
  name: 'budget-cmg'
  properties: {
    category: 'Cost'
    amount: budgetUsd
    timeGrain: 'Monthly'
    timePeriod: { startDate: budgetStart }
    notifications: {
      spent80: { enabled: true, operator: 'GreaterThanOrEqualTo', threshold: 80, thresholdType: 'Actual'
                 contactEmails: [ alertEmail ], contactGroups: [ actionGroup.id ] }
      forecast100: { enabled: true, operator: 'GreaterThanOrEqualTo', threshold: 100, thresholdType: 'Forecasted'
                     contactEmails: [ alertEmail ], contactGroups: [ actionGroup.id ] }
    }
  }
}

output actionGroupId string = actionGroup.id
