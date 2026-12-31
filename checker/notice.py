"""What the rep reads when an email comes back.

The gateway refuses a returned email during the SMTP session with one reply
line: `550 5.7.1 <text>`. Exchange Online fails the message and sends the
rep a non-delivery report (NDR) with the original attached. The NDR's top part
is Exchange's own generic text. The gateway's line appears in the NDR's
details ("Remote server returned '550 5.7.1 ...'"), so that line has to say
everything: what was flagged, why, and how to fix it.

Limits that shape the text:
- One line, ASCII only. RFC 5321 caps a reply line at 512 octets including
  the code and CRLF, so the text stays under 450 characters.
- No email content in it, only the finding. The NDR goes to the sender, but
  the line is also logged by both mail systems.
"""
from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from checker.check import Verdict

MAX_TEXT = 450


def _ascii(s: str) -> str:
    s = s.replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"')
    s = s.encode("ascii", "replace").decode()
    return re.sub(r"\s+", " ", s).strip()


def _ndr_sentence(s: str) -> str:
    """One sentence for the single-line SMTP reply: capital first, exactly one full stop last."""
    s = s.strip().rstrip(".")
    return s[:1].upper() + s[1:] + "." if s else ""


def reject_text(verdict: Verdict, check_id: str) -> str:
    """The text after `550 5.7.1 `: what, why, how to fix, and a reference."""
    rs = [r for r in verdict.rep_reasons() if r.route == "return"] or verdict.rep_reasons()
    flagged = []
    for r in rs:
        f = r.flagged or r.text
        if f not in flagged:
            flagged.append(f)
    first = rs[0] if rs else None
    ref = f"Ref {check_id[:8]}"
    parts = ["Not sent: the compliance check returned this email to you.",
             "Flagged: " + _ndr_sentence("; ".join(flagged[:3]) or "an item the compliance check flagged")]
    if first is not None and first.why:
        parts.append("Why: " + _ndr_sentence(first.why))
    if first is not None and first.fix:
        parts.append("Fix: " + _ndr_sentence(first.fix) + " Then send it again.")
    text = _ascii(" ".join(parts))
    budget = MAX_TEXT - len(ref) - 1
    if len(text) > budget:
        text = text[: budget - 3].rstrip() + "..."
    return f"{text} {ref}"


def reject_line(verdict: Verdict, check_id: str) -> str:
    return f"550 5.7.1 {reject_text(verdict, check_id)}"
