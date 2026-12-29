"""Loop guard logic, as the Exchange transport rule applies it.

Exchange Online can't run our code, so the guard lives in the rule. This
module models the rule so the choice can be tested.

The rule must route field mail to the gateway unless the message is coming
back from the gateway itself. There are two ways to tell:

- by header: skip when the message carries the gateway's audit header.
  A sender can set any X- header through Microsoft Graph, so a rep could
  skip the gateway. We saw this happen in a test tenant.
- by sender IP: skip when the message arrives from the gateway's fixed
  egress IP. A rep can't send from that address.

Use the IP. The header stays, for audit only, and the gateway drops any
copy of it that arrives from outside.
"""
from __future__ import annotations

import ipaddress
from dataclasses import dataclass, field

AUDIT_HEADER = "X-Gateway-Check"


@dataclass
class Submission:
    sender_groups: set[str]
    has_external_recipient: bool
    sender_ip: str | None          # None for mail a user submitted, not received over SMTP
    headers: dict[str, str] = field(default_factory=dict)


def _in_ranges(ip: str | None, ranges: list[str]) -> bool:
    if not ip:
        return False
    addr = ipaddress.ip_address(ip)
    return any(addr in ipaddress.ip_network(r, strict=False) for r in ranges)


def routes_to_gateway(msg: Submission, group: str, gateway_ranges: list[str], design: str = "ip") -> bool:
    """True when the transport rule would send this message to the gateway connector."""
    if group not in msg.sender_groups or not msg.has_external_recipient:
        return False
    if design == "ip":
        # -ExceptIfSenderIpRanges <gateway egress IP>
        return not _in_ranges(msg.sender_ip, gateway_ranges)
    if design == "header":
        # -ExceptIfHeaderContainsMessageHeader X-Gateway-Check. Shown here to test why it fails.
        return AUDIT_HEADER.lower() not in {k.lower() for k in msg.headers}
    raise ValueError(design)
