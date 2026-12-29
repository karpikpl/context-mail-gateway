#!/bin/sh
# Runs after `azd provision`. Without your own certificate (CERT_VAULT_ID and
# CERT_SECRET_NAME), puts a self-signed one for the gateway's host name in Key
# Vault if there isn't one, then restarts the app so it loads it. Self-signed
# is for local or dev use: Exchange needs a public CA certificate for a name
# that is an accepted domain in the tenant.
#
# Key Vault has public network access off (the app reads it through a private
# endpoint), so this writes the secret through Azure Resource Manager, which
# needs no network path to the vault. The certificate is self-signed: enough
# for STARTTLS and for an outbound connector that requires TLS without
# validating the name. For Exchange's domain validation and the inbound
# connector's certificate check, put a public CA certificate for your own
# host name in the same secret (docs/exchange-handoff.md). The gateway checks
# for a new version every five minutes and restarts to load it.
set -eu

eval "$(azd env get-values)"
if [ "${CERT_IS_BYO:-false}" = "true" ]; then
  echo "certificate comes from ${CERT_SECRET_NAME} in your own Key Vault; no self-signed certificate"
  exit 0
fi
: "${AZURE_SUBSCRIPTION_ID:?}" "${AZURE_RESOURCE_GROUP:?}" "${KEY_VAULT_NAME:?}" "${GATEWAY_FQDN:?}" "${GATEWAY_APP_NAME:?}"

secret="https://management.azure.com/subscriptions/${AZURE_SUBSCRIPTION_ID}/resourceGroups/${AZURE_RESOURCE_GROUP}/providers/Microsoft.KeyVault/vaults/${KEY_VAULT_NAME}/secrets/smtp-cert?api-version=2023-07-01"

if az rest --method get --url "$secret" -o none 2>/dev/null; then
  echo "smtp-cert already in $KEY_VAULT_NAME"
  exit 0
fi

dir=$(mktemp -d)
trap 'rm -rf "$dir"' EXIT
chmod 700 "$dir"
openssl req -x509 -newkey rsa:2048 -nodes -days 365 -subj "/CN=${GATEWAY_FQDN}" \
  -addext "subjectAltName=DNS:${GATEWAY_FQDN}" -keyout "$dir/key.pem" -out "$dir/cert.pem" 2>/dev/null
cat "$dir/key.pem" "$dir/cert.pem" > "$dir/both.pem"
python3 - "$dir/both.pem" "$dir/body.json" <<'PY'
import json, sys
pem = open(sys.argv[1]).read()
json.dump({"properties": {"value": pem, "contentType": "application/x-pem-file"}}, open(sys.argv[2], "w"))
PY
az rest --method put --url "$secret" --body @"$dir/body.json" -o none
echo "stored a self-signed certificate for $GATEWAY_FQDN as secret smtp-cert"

rev=$(az containerapp show -g "$AZURE_RESOURCE_GROUP" -n "$GATEWAY_APP_NAME" --query properties.latestRevisionName -o tsv)
az containerapp revision restart -g "$AZURE_RESOURCE_GROUP" -n "$GATEWAY_APP_NAME" --revision "$rev" -o none || true
