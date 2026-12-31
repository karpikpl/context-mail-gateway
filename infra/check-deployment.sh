#!/usr/bin/env bash
# Read-only check of a deployed gateway. Changes nothing in Azure, DNS or Exchange.
#
#   infra/check-deployment.sh [--smoke-job <job name>]
#
# Run from the repo root of a deployed gateway, with az signed in to its subscription. Names come
# from the azd environment and the template (the NAT gateway is nat-cmg). Checks:
# 1. the gateway app is running;
# 2. the NAT gateway has exactly one public IP, and it is the one the azd environment names as
#    GATEWAY_EGRESS_IP (the address the Exchange transport rule excepts as its loop guard);
# 3. that IP is not on the Spamhaus ZEN blocklist. A new cloud IP can arrive listed, and Exchange
#    refuses mail from a listed IP until the inbound connector recognises the gateway. Spamhaus
#    refuses queries from public resolvers; the script tests the resolver with Spamhaus's test
#    entry first and reports WARN, not PASS, when it gets no usable answer: repeat the lookup
#    from inside Azure;
# 4. the SMTP host name resolves to the same address as the gateway's own name;
# 5. the gateway refuses mail from other tenants (ALLOWED_TENANT_ID is set);
# 6. with --smoke-job: the last run of that Container Apps job succeeded.
# Prints PASS, WARN or FAIL per check and exits 1 if any check failed.
set -uo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
SMOKE=""
while [ $# -gt 0 ]; do
  case "$1" in
    --smoke-job) SMOKE="$2"; shift 2 ;;
    *) echo "unknown argument $1" >&2; exit 2 ;;
  esac
done
FAILED=0
say() { printf '%-4s %s%s\n' "$1" "$2" "${3:+: $3}"; [ "$1" = FAIL ] && FAILED=1; return 0; }
# azd prints "ERROR: key not found" on stdout, so keep a value only when azd succeeds.
get() { local v; v=$(cd "$ROOT" && azd env get-value "$1" 2>/dev/null) || return 1; printf '%s' "$v"; }
resolve() { getent ahostsv4 "$1" 2>/dev/null | awk '{print $1; exit}'; }

RG=$(get AZURE_RESOURCE_GROUP); APP=$(get GATEWAY_APP_NAME)
if [ -z "$RG" ] || [ -z "$APP" ]; then say FAIL "azd environment" "AZURE_RESOURCE_GROUP or GATEWAY_APP_NAME missing; run where the gateway was deployed"; exit 1; fi
say PASS "azd environment"

# 1
STATUS=$(az containerapp show -g "$RG" -n "$APP" --query properties.runningStatus -o tsv 2>/dev/null)
[ "$STATUS" = Running ] && say PASS "gateway app $APP" Running || say FAIL "gateway app $APP" "${STATUS:-not found or not readable}"

# 2
IP_IDS=$(az network nat gateway show -g "$RG" -n nat-cmg --query "publicIpAddresses[].id" -o tsv 2>/dev/null)
COUNT=$(printf '%s' "$IP_IDS" | grep -c . || true)
EGRESS=""
if [ "$COUNT" = 1 ]; then
  EGRESS=$(az network public-ip show --ids "$IP_IDS" --query ipAddress -o tsv 2>/dev/null)
  say PASS "NAT gateway has one public IP" "${IP_IDS##*/}"
else
  say FAIL "NAT gateway has one public IP" "found $COUNT"
fi
WANT=$(get GATEWAY_EGRESS_IP || true)
if [ -n "$EGRESS" ] && [ "$EGRESS" = "$WANT" ]; then say PASS "GATEWAY_EGRESS_IP is the NAT's IP"
else say FAIL "GATEWAY_EGRESS_IP is the NAT's IP" "the azd environment names another address; run azd provision, then update the transport rule's exception"; fi

# 3
if [ -n "$EGRESS" ]; then
  REVERSED=$(printf '%s' "$EGRESS" | awk -F. '{print $4"."$3"."$2"."$1}')
  ANSWER=$(resolve "$REVERSED.zen.spamhaus.org")
  # The name below is Spamhaus's test entry, always listed. If this resolver doesn't say so, an empty
  # answer for the egress IP proves nothing.
  TEST=$(resolve "2.0.0.127.zen.spamhaus.org")
  case "$TEST" in 127.0.0.*) ;; *) [ -z "$ANSWER" ] && ANSWER="unusable" ;; esac
  case "$ANSWER" in
    "") say PASS "egress IP on Spamhaus ZEN" "not listed" ;;
    unusable|127.255.255.*) say WARN "egress IP on Spamhaus ZEN" "this resolver gets no usable answer from Spamhaus; check from inside Azure" ;;
    *) say FAIL "egress IP on Spamhaus ZEN" "listed ($ANSWER)" ;;
  esac
fi

# 4
HOST=$(get SMTP_HOSTNAME_IN_USE || true); FQDN=$(get GATEWAY_FQDN || true)
if [ -n "$HOST" ] && [ -n "$FQDN" ]; then
  A=$(resolve "$HOST"); B=$(resolve "$FQDN")
  if [ -n "$A" ] && [ "$A" = "$B" ]; then say PASS "SMTP host name resolves to the gateway"
  else say FAIL "SMTP host name resolves to the gateway" "the two names resolve to different addresses, or one does not resolve"; fi
else
  say WARN "SMTP host name resolves to the gateway" "SMTP_HOSTNAME_IN_USE or GATEWAY_FQDN not in the azd environment"
fi

# 5
TENANT=$(az containerapp show -g "$RG" -n "$APP" --query "properties.template.containers[0].env[?name=='ALLOWED_TENANT_ID'].value | [0]" -o tsv 2>/dev/null)
[ -n "$TENANT" ] && say PASS "ALLOWED_TENANT_ID is set" || say FAIL "ALLOWED_TENANT_ID is set" "the gateway accepts mail from any tenant"

# 6
if [ -n "$SMOKE" ]; then
  LAST=$(az containerapp job execution list -g "$RG" -n "$SMOKE" --query "sort_by([], &properties.startTime)[-1].[properties.status, properties.startTime]" -o tsv 2>/dev/null | tr '\n\t' '  ')
  case "$LAST" in
    Succeeded*) say PASS "last run of job $SMOKE" "$LAST" ;;
    "") say WARN "last run of job $SMOKE" "never run, or the job is not readable" ;;
    *) say WARN "last run of job $SMOKE" "$LAST" ;;
  esac
fi
exit $FAILED
