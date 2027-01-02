#!/usr/bin/env bash
# Creates the routing rule watch (threat model T4): a Container Apps job in the gateway's environment that
# runs infra/exchange/rule-watch.ps1 every 15 minutes, and the log alert `cmg-routing-rule-changed`.
#
# Before: an app registration with Exchange.ManageAsApp (admin consent), a federated credential that trusts
# the job's user-assigned managed identity, its service principal in an Exchange role group with
# View-Only Configuration only (New-ServicePrincipal, New-RoleGroup). No secret anywhere.
#
#   RG=rg-context-mail-gateway ENV=cae-cmg IDENTITY=id-cmg-rulewatch APP_ID=<app> \
#   ORGANIZATION=<tenant>.onmicrosoft.com RULE='<routing rule name>' CONNECTOR='<gateway connector name>' \
#   WORKSPACE_ID=<Log Analytics resource ID the environment logs to> ACTION_GROUP_ID=<action group resource ID> \
#   infra/exchange/rule-watch.sh [--test-fire]
#
# --test-fire: one run with RW_EXPECT_STATE=Disabled, so the live, enabled rule reads as wrong and the
# alert fires, without touching the rule. Cost: about 96 runs a day of under a minute at 0.25 vCPU (inside
# the Container Apps free grant) and one log alert at PT15M (about USD 0.50 a month at list prices).
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
JOB=${JOB:-cmg-rule-watch}
IMAGE=${IMAGE:-mcr.microsoft.com/powershell:lts-ubuntu-22.04}
: "${RG:?}" "${ENV:?}" "${IDENTITY:?}" "${APP_ID:?}" "${ORGANIZATION:?}" "${RULE:?}" "${CONNECTOR:?}"
TENANT_ID=$(az account show --query tenantId -o tsv)
SUB=$(az account show --query id -o tsv)
MI_ID=$(az identity show -g "$RG" -n "$IDENTITY" --query id -o tsv)
MI_CLIENT=$(az identity show -g "$RG" -n "$IDENTITY" --query clientId -o tsv)
ENV_ID=$(az containerapp env show -g "$RG" -n "$ENV" --query id -o tsv)
LOC=$(az containerapp env show -g "$RG" -n "$ENV" --query location -o tsv)
# pwsh -EncodedCommand takes the script as base64 UTF-16LE, so it needs no image of its own.
ENCODED=$(iconv -f UTF-8 -t UTF-16LE "$HERE/rule-watch.ps1" | base64 -w0)

body() {  # $1: trigger (Schedule or Manual), $2: RW_EXPECT_STATE
  python3 - "$@" <<PY
import json, sys
trigger, expect = sys.argv[1], sys.argv[2]
env = {"RW_TENANT_ID": "$TENANT_ID", "RW_APP_ID": "$APP_ID", "RW_ORGANIZATION": "$ORGANIZATION", "RW_RULE": """$RULE""",
       "RW_CONNECTOR": """$CONNECTOR""", "AZURE_CLIENT_ID": "$MI_CLIENT", "RW_EXPECT_STATE": expect}
cfg = {"triggerType": trigger, "replicaTimeout": 600, "replicaRetryLimit": 0}
if trigger == "Schedule":
    cfg["scheduleTriggerConfig"] = {"cronExpression": "*/15 * * * *", "parallelism": 1, "replicaCompletionCount": 1}
else:
    cfg["manualTriggerConfig"] = {"parallelism": 1, "replicaCompletionCount": 1}
print(json.dumps({"location": "$LOC", "identity": {"type": "UserAssigned", "userAssignedIdentities": {"$MI_ID": {}}},
  "tags": {"purpose": "Exchange routing rule watch (threat model T4)"},
  "properties": {"environmentId": "$ENV_ID", "configuration": cfg,
    "template": {"containers": [{"name": "rule-watch", "image": "$IMAGE", "command": ["pwsh"],
      "args": ["-NoProfile", "-NonInteractive", "-EncodedCommand", "$ENCODED"],
      "env": [{"name": k, "value": v} for k, v in env.items()], "resources": {"cpu": 0.25, "memory": "0.5Gi"}}]}}}))
PY
}
API="https://management.azure.com/subscriptions/$SUB/resourceGroups/$RG/providers/Microsoft.App/jobs"
if [[ "${1:-}" == "--test-fire" ]]; then
  body Manual Disabled > /tmp/rule-watch-test.json
  az rest --method put --url "$API/$JOB-firetest?api-version=2024-03-01" --body @/tmp/rule-watch-test.json -o none
  az rest --method post --url "$API/$JOB-firetest/start?api-version=2024-03-01" --query name -o tsv
  echo "delete the test job after the alert fired: az containerapp job delete -g $RG -n $JOB-firetest --yes"
  exit 0
fi
body Schedule Enabled > /tmp/rule-watch.json
az rest --method put --url "$API/$JOB?api-version=2024-03-01" --body @/tmp/rule-watch.json -o none
rm -f /tmp/rule-watch.json
# One run now, so the alert below doesn't start with "no line in 45 minutes".
az rest --method post --url "$API/$JOB/start?api-version=2024-03-01" -o none

: "${WORKSPACE_ID:?}" "${ACTION_GROUP_ID:?}"
# Fires on an "alert" line, or when no line arrived in 45 minutes (the job stopped or lost its access).
QUERY=$(cat <<'KQL'
let lines = ContainerAppConsoleLogs
    | where TimeGenerated > ago(45m)
    | where ContainerGroupName startswith 'cmg-rule-watch-' and Log startswith 'rule-watch '
    | extend s = parse_json(substring(Log, 11));
let bad = lines | where tostring(s.status) != 'ok'
    | project TimeGenerated, why = strcat_array(s.reasons, '; ');
let silent = print n = toscalar(lines | count) | where n == 0
    | project TimeGenerated = now(), why = 'no rule-watch line in 45 minutes';
union bad, silent
KQL
)
python3 - "$QUERY" > /tmp/rule-watch-alert.json <<PY
import json, sys
print(json.dumps({"location": "$LOC", "kind": "LogAlert", "properties": {
  "displayName": "cmg-routing-rule-changed", "severity": 1, "enabled": True, "scopes": ["$WORKSPACE_ID"],
  "description": "The Exchange rule that routes external mail to the gateway is disabled, changed, outranked or its connector is off, or the rule watch stopped reporting. Mail may be leaving unchecked.",
  "evaluationFrequency": "PT15M", "windowSize": "PT1H", "autoMitigate": True,
  "criteria": {"allOf": [{"query": sys.argv[1], "timeAggregation": "Count", "operator": "GreaterThan", "threshold": 0,
                          "failingPeriods": {"numberOfEvaluationPeriods": 1, "minFailingPeriodsToAlert": 1}}]},
  "actions": {"actionGroups": ["$ACTION_GROUP_ID"]}}}))
PY
az rest --method put --url "https://management.azure.com/subscriptions/$SUB/resourceGroups/$RG/providers/Microsoft.Insights/scheduledQueryRules/cmg-routing-rule-changed?api-version=2023-03-15-preview" \
  --body @/tmp/rule-watch-alert.json -o none
rm -f /tmp/rule-watch-alert.json
echo "job $JOB (every 15 min) and alert cmg-routing-rule-changed in $RG"
