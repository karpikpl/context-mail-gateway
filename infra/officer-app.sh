#!/usr/bin/env bash
# The officer API's Entra app registration (docs/officer-api.md), idempotent.
#
#   infra/officer-app.sh [--name "Compliance holds API"] [--assign-group <group object id>]...
#                        [--assign-app <client app id>]... [--assign-appeal-group <group object id>]...
#                        [--assign-drafts-group <group object id>]... [--dry-run]
#
# Creates or updates, in the tenant of the signed-in Azure CLI:
# - an app registration with app ID URI api://<client id>, v2 tokens, the app
#   role Holds.Review (users and applications) and the delegated scope
#   Holds.Access, which a review screen asks for on behalf of the signed-in officer
#   (Entra refuses a scope and a role with the same value), and the app role
#   Holds.Appeal (users only), with which a rep appeals their own returned email, and the
#   app role Drafts.Register (users only), with which a CRM registers the signed-in rep's
#   draft before it is sent (docs/draft-registration.md);
# - its service principal, with assignment required, so only people and apps
#   given the role can get a token for it;
# - role assignments for each --assign-group (the compliance officers), each
#   --assign-app (for example a test runner) and each --assign-appeal-group (the
#   reps who may appeal, Holds.Appeal) and each --assign-drafts-group (the people
#   whose CRM drafts are registered, Drafts.Register), skipped when they exist.
# Then sets OFFICER_API_CLIENT_ID in the current azd environment, so the next
# `azd provision` creates the officer API app.
#
# Needs: az signed in as someone who can create app registrations and assign
# app roles (Application Administrator or Cloud Application Administrator).
set -euo pipefail

NAME="Compliance holds API"
ASSIGN_GROUPS=()
APPS=()
APPEAL_GROUPS=()
DRAFTS_GROUPS=()
DRY=0
while [ $# -gt 0 ]; do
  case "$1" in
    --name) NAME="$2"; shift 2 ;;
    --assign-group) ASSIGN_GROUPS+=("$2"); shift 2 ;;
    --assign-app) APPS+=("$2"); shift 2 ;;
    --assign-appeal-group) APPEAL_GROUPS+=("$2"); shift 2 ;;
    --assign-drafts-group) DRAFTS_GROUPS+=("$2"); shift 2 ;;
    --dry-run) DRY=1; shift ;;
    *) echo "unknown argument $1" >&2; exit 2 ;;
  esac
done

G=https://graph.microsoft.com/v1.0
ROLE=Holds.Review
APPEAL_ROLE=Holds.Appeal
DRAFTS_ROLE=Drafts.Register
DRAFTS_DESC='Can have their own draft checked and registered before it is sent; the gateway then sends it unchanged without asking the model again.'
SCOPE=Holds.Access   # Entra refuses a scope and an app role with the same value
run() { if [ "$DRY" = 1 ]; then echo "would: $*"; else "$@"; fi; }

app_json=$(az rest --method GET --url "$G/applications?\$filter=displayName eq '$NAME'&\$select=id,appId,appRoles,api,identifierUris" -o json)
count=$(echo "$app_json" | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["value"]))')

if [ "$count" = 0 ]; then
  role_id=$(python3 -c 'import uuid; print(uuid.uuid4())')
  appeal_role_id=$(python3 -c 'import uuid; print(uuid.uuid4())')
  drafts_role_id=$(python3 -c 'import uuid; print(uuid.uuid4())')
  scope_id=$(python3 -c 'import uuid; print(uuid.uuid4())')
  body=$(cat <<EOF
{"displayName": "$NAME", "signInAudience": "AzureADMyOrg",
 "api": {"requestedAccessTokenVersion": 2,
   "oauth2PermissionScopes": [{"id": "$scope_id", "value": "$SCOPE", "type": "Admin", "isEnabled": true,
     "adminConsentDisplayName": "Review held email",
     "adminConsentDescription": "List held email, read its redacted text, release it or return it to the sender, as the signed-in reviewer.",
     "userConsentDisplayName": "Review held email",
     "userConsentDescription": "Review held email as you."}]},
 "appRoles": [{"id": "$role_id", "value": "$ROLE", "isEnabled": true, "allowedMemberTypes": ["User", "Application"],
   "displayName": "Compliance reviewer",
   "description": "Can list held email, read its redacted text, release it or return it to the sender."},
  {"id": "$appeal_role_id", "value": "$APPEAL_ROLE", "isEnabled": true, "allowedMemberTypes": ["User"],
   "displayName": "Appeal a returned email",
   "description": "Can ask for a review of their own returned email; a compliance reviewer releases it or confirms the return."},
  {"id": "$drafts_role_id", "value": "$DRAFTS_ROLE", "isEnabled": true, "allowedMemberTypes": ["User"],
   "displayName": "Register a draft before sending", "description": "$DRAFTS_DESC"}]}
EOF
)
  if [ "$DRY" = 1 ]; then echo "would create app registration '$NAME'"; exit 0; fi
  created=$(az rest --method POST --url "$G/applications" --headers Content-Type=application/json --body "$body" -o json)
  obj=$(echo "$created" | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')
  app_id=$(echo "$created" | python3 -c 'import json,sys; print(json.load(sys.stdin)["appId"])')
  echo "created app registration '$NAME'"
else
  obj=$(echo "$app_json" | python3 -c 'import json,sys; print(json.load(sys.stdin)["value"][0]["id"])')
  app_id=$(echo "$app_json" | python3 -c 'import json,sys; print(json.load(sys.stdin)["value"][0]["appId"])')
  role_id=$(echo "$app_json" | python3 -c "import json,sys; print(next(r['id'] for r in json.load(sys.stdin)['value'][0]['appRoles'] if r['value']=='$ROLE'))")
  echo "app registration '$NAME' exists"
  appeal_role_id=$(echo "$app_json" | python3 -c "import json,sys; print(next((r['id'] for r in json.load(sys.stdin)['value'][0]['appRoles'] if r['value']=='$APPEAL_ROLE'), ''))")
  if [ -z "$appeal_role_id" ]; then
    appeal_role_id=$(python3 -c 'import uuid; print(uuid.uuid4())')
    roles=$(echo "$app_json" | python3 -c "
import json, sys
roles = json.load(sys.stdin)['value'][0]['appRoles']
roles.append({'id': '$appeal_role_id', 'value': '$APPEAL_ROLE', 'isEnabled': True, 'allowedMemberTypes': ['User'],
              'displayName': 'Appeal a returned email',
              'description': 'Can ask for a review of their own returned email; a compliance reviewer releases it or confirms the return.'})
print(json.dumps({'appRoles': roles}))")
    run az rest --method PATCH --url "$G/applications/$obj" --headers Content-Type=application/json --body "$roles" -o none
    echo "added app role $APPEAL_ROLE"
    app_json=$(az rest --method GET --url "$G/applications?\$filter=displayName eq '$NAME'&\$select=id,appId,appRoles,api,identifierUris" -o json)
  fi
  drafts_role_id=$(echo "$app_json" | python3 -c "import json,sys; print(next((r['id'] for r in json.load(sys.stdin)['value'][0]['appRoles'] if r['value']=='$DRAFTS_ROLE'), ''))")
  if [ -z "$drafts_role_id" ]; then
    drafts_role_id=$(python3 -c 'import uuid; print(uuid.uuid4())')
    roles=$(echo "$app_json" | DESC="$DRAFTS_DESC" python3 -c "
import json, os, sys
roles = json.load(sys.stdin)['value'][0]['appRoles']
roles.append({'id': '$drafts_role_id', 'value': '$DRAFTS_ROLE', 'isEnabled': True, 'allowedMemberTypes': ['User'],
              'displayName': 'Register a draft before sending', 'description': os.environ['DESC']})
print(json.dumps({'appRoles': roles}))")
    run az rest --method PATCH --url "$G/applications/$obj" --headers Content-Type=application/json --body "$roles" -o none
    echo "added app role $DRAFTS_ROLE"
  fi
fi

uris=$(az rest --method GET --url "$G/applications/$obj?\$select=identifierUris" -o json | python3 -c 'import json,sys; print(" ".join(json.load(sys.stdin)["identifierUris"]))')
if [[ " $uris " != *" api://$app_id "* ]]; then
  # A new app may take a few seconds to accept its own ID in the URI.
  for i in 1 2 3 4 5 6; do
    if run az rest --method PATCH --url "$G/applications/$obj" --headers Content-Type=application/json \
         --body "{\"identifierUris\": [\"api://$app_id\"]}" -o none 2>/dev/null; then break; fi
    sleep 10
  done
  echo "set app ID URI api://$app_id"
fi

sp=$(az rest --method GET --url "$G/servicePrincipals?\$filter=appId eq '$app_id'&\$select=id" -o json | python3 -c 'import json,sys; v=json.load(sys.stdin)["value"]; print(v[0]["id"] if v else "")')
if [ -z "$sp" ]; then
  sp=$(az rest --method POST --url "$G/servicePrincipals" --headers Content-Type=application/json \
        --body "{\"appId\": \"$app_id\", \"appRoleAssignmentRequired\": true}" -o json | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')
  echo "created service principal"
else
  run az rest --method PATCH --url "$G/servicePrincipals/$sp" --headers Content-Type=application/json \
    --body '{"appRoleAssignmentRequired": true}' -o none
fi

assigned=$(az rest --method GET --url "$G/servicePrincipals/$sp/appRoleAssignedTo?\$select=principalId,appRoleId" -o json)
has() { echo "$assigned" | python3 -c "import json,sys; print(any(a['principalId']=='$1' and a['appRoleId']=='${2:-$role_id}' for a in json.load(sys.stdin)['value']))"; }

for g in "${ASSIGN_GROUPS[@]:-}"; do
  [ -z "$g" ] && continue
  if [ "$(has "$g")" = True ]; then echo "group $g already has $ROLE"; continue; fi
  run az rest --method POST --url "$G/servicePrincipals/$sp/appRoleAssignedTo" --headers Content-Type=application/json \
    --body "{\"principalId\": \"$g\", \"resourceId\": \"$sp\", \"appRoleId\": \"$role_id\"}" -o none
  echo "assigned $ROLE to group $g"
done

for a in "${APPS[@]:-}"; do
  [ -z "$a" ] && continue
  client_sp=$(az rest --method GET --url "$G/servicePrincipals?\$filter=appId eq '$a'&\$select=id" -o json | python3 -c 'import json,sys; v=json.load(sys.stdin)["value"]; print(v[0]["id"] if v else "")')
  if [ -z "$client_sp" ]; then echo "no service principal for app $a" >&2; exit 1; fi
  if [ "$(has "$client_sp")" = True ]; then echo "app $a already has $ROLE"; continue; fi
  run az rest --method POST --url "$G/servicePrincipals/$sp/appRoleAssignedTo" --headers Content-Type=application/json \
    --body "{\"principalId\": \"$client_sp\", \"resourceId\": \"$sp\", \"appRoleId\": \"$role_id\"}" -o none
  echo "assigned $ROLE to app $a"
done

for g in "${APPEAL_GROUPS[@]:-}"; do
  [ -z "$g" ] && continue
  if [ "$(has "$g" "$appeal_role_id")" = True ]; then echo "group $g already has $APPEAL_ROLE"; continue; fi
  run az rest --method POST --url "$G/servicePrincipals/$sp/appRoleAssignedTo" --headers Content-Type=application/json \
    --body "{\"principalId\": \"$g\", \"resourceId\": \"$sp\", \"appRoleId\": \"$appeal_role_id\"}" -o none
  echo "assigned $APPEAL_ROLE to group $g"
done

for g in "${DRAFTS_GROUPS[@]:-}"; do
  [ -z "$g" ] && continue
  if [ "$(has "$g" "$drafts_role_id")" = True ]; then echo "group $g already has $DRAFTS_ROLE"; continue; fi
  run az rest --method POST --url "$G/servicePrincipals/$sp/appRoleAssignedTo" --headers Content-Type=application/json \
    --body "{\"principalId\": \"$g\", \"resourceId\": \"$sp\", \"appRoleId\": \"$drafts_role_id\"}" -o none
  echo "assigned $DRAFTS_ROLE to group $g"
done

if command -v azd >/dev/null && [ "$DRY" = 0 ]; then
  azd env set OFFICER_API_CLIENT_ID "$app_id" >/dev/null && echo "azd env: OFFICER_API_CLIENT_ID set"
fi
echo "scope for a review screen: api://$app_id/$SCOPE"
