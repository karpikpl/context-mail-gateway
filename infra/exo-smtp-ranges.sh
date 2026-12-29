#!/bin/sh
# Prints the IP ranges Exchange Online uses to deliver mail on TCP 25, from
# Microsoft's endpoints web service (service area Exchange, endpoint set id 10,
# *.mail.protection.outlook.com). Compare with allowedSmtpSourceRanges in
# infra/main.bicep. Microsoft publishes changes at the endpoints change log:
# https://learn.microsoft.com/microsoft-365/enterprise/microsoft-365-ip-web-service
#
#   infra/exo-smtp-ranges.sh          IPv4, one per line
#   infra/exo-smtp-ranges.sh --all    IPv4 and IPv6
#   infra/exo-smtp-ranges.sh --bicep  IPv4 as a Bicep array body
set -eu
mode="${1:-}"
id=$(python3 -c 'import uuid; print(uuid.uuid4())')
curl -fsS "https://endpoints.office.com/endpoints/worldwide?clientrequestid=${id}&ServiceAreas=Exchange" |
python3 -c '
import json, sys
mode = sys.argv[1]
sets = [e for e in json.load(sys.stdin) if e.get("id") == 10]
if not sets or "25" not in sets[0].get("tcpPorts", "").split(","):
    sys.exit("endpoint set 10 not found or no longer on port 25: check the web service by hand")
ips = sorted(set(sets[0].get("ips", [])))
if mode != "--all":
    ips = [i for i in ips if ":" not in i]
for i in ips:
    print(f"  \x27{i}\x27" if mode == "--bicep" else i)
' "$mode"
