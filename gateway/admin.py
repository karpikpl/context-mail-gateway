"""Held mail, from the command line: list, release, reject.

    python gateway/admin.py list                                # what a reviewer sees
    python gateway/admin.py release <hold-id> <officer>
    python gateway/admin.py reject <hold-id> <officer>
    python gateway/admin.py reveal <hold-id> <officer> <reason> # the original, logged

A reviewer sees the redacted text, the same text the model read (names with a
title, email addresses, phone numbers and ten-digit IDs replaced by tokens),
and the reasons. The original is kept for release. Showing it is a separate,
logged action that needs a reason. Redaction is pattern based: names without
a title, and identifiers in other formats, get through.

Uses the same settings as the gateway (HOLD_STORE, HOLD_BLOB_URL, and for
release DELIVERY, RELAY_HOST and the certificate). In Azure the hold store is
reachable only from inside the VNet, so run it as a Container Apps job in the
gateway's environment (docs/exchange-handoff.md). There is no officer UI in
this repo; this is the stand-in.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

# Runs as a script too (a job's arguments can't start with "-m").
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from gateway.holds import store_from_env  # noqa: E402
from gateway.server import _cert_files, build_delivery  # noqa: E402


def review_view(h) -> dict:
    """What a reviewer sees: no addresses, no original text."""
    return {"id": h.id, "queue": h.queue, "received": h.received, "recipients": len(h.rcpt_tos),
            "reasons": [{"text": r.get("text"), "flagged": r.get("flagged"), "why": r.get("why")}
                        for r in h.record.get("reasons", [])],
            "redacted_text": h.record.get("review_text", "")}


def main(argv: list[str]) -> int:
    store = store_from_env()
    if not argv or argv[0] == "list":
        for h in store.pending():
            print(json.dumps(review_view(h)))
        return 0
    if argv[0] == "reveal" and len(argv) >= 4:
        sys.stdout.write(store.reveal(argv[1], argv[2], " ".join(argv[3:])).decode("utf-8", "replace"))
        return 0
    if argv[0] in ("release", "reject") and len(argv) == 3:
        if argv[0] == "release":
            cert, key, _ = _cert_files()
            h = store.release(argv[1], argv[2], build_delivery(cert, key))
        else:
            h = store.reject(argv[1], argv[2])
        print(json.dumps({"id": h.id, "decision": h.decision, "by": h.decided_by}))
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
