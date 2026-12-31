"""Held mail, from the command line: list, release, reject.

    python gateway/admin.py list                                # what a reviewer sees
    python gateway/admin.py release <hold-id> <officer>
    python gateway/admin.py reject <hold-id> <officer>
    python gateway/admin.py reveal <hold-id> <officer> <reason> # the original, logged
    python gateway/admin.py archive <hold-id>...                # test data out of the live store, kept

`list` shows the redacted text the model read (names with a title, email
addresses, phone numbers and ten-digit IDs replaced by tokens) and the reasons.
The original is kept for release. Showing it is a separate, logged action that
needs a reason. Redaction is pattern based: other names, and identifiers in
other formats, get through.

Uses the same settings as the gateway (HOLD_STORE, HOLD_BLOB_URL, and for
release DELIVERY with RELAY_HOST and the certificate, or with
RELAY_TRANSPORT=graph and APPROVED_TOKEN_SECRET_URI). Release refuses to run
without DELIVERY: unset, it would hand the message to the mock and mark the
hold released with nothing sent. In Azure the hold store is
reachable only from inside the VNet, so run it as a Container Apps job in the
gateway's environment (docs/exchange-handoff.md). A review screen uses the
officer API instead (gateway/officer.py, docs/officer-api.md).
"""
from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path

# Runs as a script too (a job's arguments can't start with "-m").
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from gateway.holds import Held, store_from_env  # noqa: E402
from gateway.server import _cert_files, build_delivery  # noqa: E402


def review_view(h: Held) -> dict:
    """What a reviewer sees: no addresses, no original text."""
    return {"id": h.id, "queue": h.queue, "received": h.received, "recipients": len(h.rcpt_tos),
            "reasons": [{"text": r.get("text"), "flagged": r.get("flagged"), "why": r.get("why")}
                        for r in h.record.get("reasons", [])],
            "redacted_text": h.record.get("review_text", "")}


def _audit(event: str, h: Held, officer: str) -> bool:
    """The decision goes into the audit record too; the officer is named on the command line."""
    from gateway.audit import AuditWriteError, audit_from_env, decision_record
    audit = audit_from_env()
    if audit is None:
        return False
    try:
        audit.append(decision_record(event, h, {"type": "admin-command", "label": officer}))
        return True
    except AuditWriteError as e:
        print(f"audit record not written: {e}", file=sys.stderr)
        return False


def main(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("azure").setLevel(logging.WARNING)
    if argv[:1] == ["release"] and not os.environ.get("DELIVERY"):
        print("release needs DELIVERY (smtp, or mock to test); copy the gateway's settings", file=sys.stderr)
        return 2
    store = store_from_env()
    if not argv or argv[0] == "list":
        for h in store.pending():
            print(json.dumps(review_view(h)))
        return 0
    if argv[0] == "archive" and len(argv) >= 2:
        # Prints what a reviewer saw through the officer API (redacted text, the
        # sender and the recipients) and the decision; the original stays in private storage.
        from gateway.officer import hold_view, set_pack
        try:
            from checker.check import load_pack
            set_pack(load_pack())
        except Exception:   # noqa: S110
            pass   # titles fall back to the stored words
        for hid in argv[1:]:
            h = store.get(hid)
            view = hold_view(h, full=True)
            where = store.archive(hid)
            print("ARCHIVED " + json.dumps({**view, "archived_to": where}))
        return 0
    if argv[0] == "reveal" and len(argv) >= 4:
        sys.stdout.write(store.reveal(argv[1], argv[2], " ".join(argv[3:])).decode("utf-8", "replace"))
        return 0
    if argv[0] in ("release", "reject") and len(argv) == 3:
        if argv[0] == "release":
            cert, key, _ = _cert_files()
            delivery = build_delivery(cert, key)
            h = store.release(argv[1], argv[2], delivery)
            print(json.dumps({"id": h.id, "decision": h.decision, "by": h.decided_by,
                              "delivery": type(delivery).__name__, "reply": getattr(delivery, "last_reply", ""),
                              "audit": _audit("released", h, argv[2])}))
            return 0
        h = store.reject(argv[1], argv[2])
        print(json.dumps({"id": h.id, "decision": h.decision, "by": h.decided_by, "audit": _audit("rejected", h, argv[2])}))
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
