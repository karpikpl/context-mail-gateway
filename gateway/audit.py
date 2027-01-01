"""An append-only audit record for every checked email, and for every reviewer decision.

One JSON document per event: `checked` (the gateway's decision: send, return or
hold), `registered_send` (a registered draft sent unchanged, with no model call:
gateway/drafts.py), `registered` (the check of a draft before it was sent), `released`, `returned`, `rejected`, `return_confirmed` (a reviewer's
decision on a hold or an appeal) and `appealed` (a rep's appeal of a return).
No email text and no full addresses: the Message-ID is hashed, senders and
recipients are kept as domains, and the sender's address also as a hash, so
the sender can look up their own email's result. Format and an example: docs/audit-record.md.

The gateway writes the `checked` record before it acts on the email. If the
write fails it answers 451, so Exchange keeps the email and tries again later:
nothing is sent, returned or held without a record. A retry is checked again
and writes another record with the same Message-ID hash.

Stores: Azure blob (a container with a time-based immutability policy, so a
record can't be changed or deleted while the policy holds), a folder, or
memory. Records for one email share a prefix, the Message-ID hash, so the
officer API reads them all with one listing.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from checker.check import Verdict
    from checker.model import DecisionClient
    from gateway.holds import Held

SCHEMA = "audit/1"


class AuditWriteError(Exception):
    pass


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def message_hash(message_id: str | None) -> str | None:
    """SHA-256 of the Message-ID as written, angle brackets included and spaces trimmed."""
    mid = (message_id or "").strip()
    if not mid:
        return None
    if not mid.startswith("<"):
        mid = f"<{mid}>"
    return hashlib.sha256(mid.encode("utf-8")).hexdigest()


def address_hash(address: str | None) -> str | None:
    """SHA-256 of an address, trimmed and lower-cased: lets the sender look up their own email's
    result (officer API GET /api/mine) without the record keeping the address."""
    a = (address or "").strip().strip("<>").strip().lower()
    return hashlib.sha256(a.encode("utf-8")).hexdigest() if a else None


def domain(address: str | None) -> str:
    a = (address or "").strip().strip("<>")
    return a.rsplit("@", 1)[1].lower() if "@" in a else ""


def _sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def pack_identity(pack: dict) -> dict:
    """The pack's name, version and content hash (pack.yaml and approved.json), and its
    registry digest when it came from one."""
    folder = Path(pack.get("_dir", ""))
    content = b"".join((folder / f).read_bytes() for f in ("pack.yaml", "approved.json") if (folder / f).exists())
    out = {"name": pack.get("pack", ""), "version": str(pack.get("version", "")), "hash": _sha256(content)}
    source = pack.get("_source", "")
    if "@sha256:" in source:
        out["image_digest"] = source.split("@", 1)[1]
    return out


def questions_hash(pack: dict) -> str:
    """The question set the model was asked: questions, options, criteria and cut-offs."""
    return _sha256(json.dumps(pack.get("questions", []), sort_keys=True, ensure_ascii=False).encode("utf-8"))


def _cutoffs(q: dict, pack: dict) -> dict:
    """The thresholds checker/routing.py applied to this question, defaults filled in."""
    if q.get("type") == "choice":
        out = {"accept_threshold": pack.get("accept_threshold"),
               "option_routes": {o: v.get("route") for o, v in (q.get("options") or {}).items()}}
    else:
        out = {"hold_at": float(q.get("hold_at", q.get("threshold", 0.5))), "route_if_true": q.get("route_if_true")}
    if "return_at" in q:
        out["return_at"] = float(q["return_at"])
    if "send_if" in q:
        out["send_if"], out["floor"] = q["send_if"], float(q["floor"])
    if q.get("flag_if_true"):
        out["flag_if_true"] = q["flag_if_true"]
    return out


def _scores(scores):
    return {k: round(float(v), 6) for k, v in scores.items()} if isinstance(scores, dict) else scores


def checked_record(rec: dict, verdict: Verdict, pack: dict, client: DecisionClient, mail_from: str, rcpt_tos: list[str],
                   event: str = "checked") -> dict:
    """The gateway's decision on one email. `rec` is the check record (check_id, message_id, verdict.record()).
    `event`: `checked`, `registered_send` or `registered` (gateway/drafts.py)."""
    answers = rec.get("answers") or {}
    questions = []
    for q in pack.get("questions", []):
        if q["id"] in answers:
            scores = answers[q["id"]]
            top = max(scores, key=scores.get) if isinstance(scores, dict) and scores else None
            questions.append({"id": q["id"], "type": q.get("type"), "scores": _scores(scores), "top": top,
                              "cutoffs": _cutoffs(q, pack)})
    reasons = [{"source": r.get("source"), "id": r.get("id"), "route": r.get("route"), "soft": bool(r.get("soft"))}
               for r in rec.get("reasons", [])]
    changed = sorted({r["id"] for r in reasons if r["source"] == "approved" and r["id"] != "required-text"})
    return {
        "schema": SCHEMA, "event": event, "at": now(),
        "message_id_sha256": message_hash(rec.get("message_id")), "check_id": rec.get("check_id"),
        "sender_domain": domain(mail_from), "sender_sha256": address_hash(mail_from),
        "recipient_domains": sorted({domain(r) for r in rcpt_tos if domain(r)}), "recipient_count": len(rcpt_tos),
        "pack": pack_identity(pack), "questions_sha256": questions_hash(pack),
        # served_by: the model name and version the service said answered, e.g. microsoft-decision-1.1.
        "model": {"client": getattr(client, "name", ""), "deployment": getattr(client, "deployment", None),
                  "served_by": rec.get("model") or None, "called": bool(rec.get("model_called")),
                  "calls": rec.get("model_calls", 0)},
        "questions": questions,
        "signals": rec.get("signals", []),
        "approved_blocks": {"matched": rec.get("approved_ids", []), "changed": changed,
                            # Withdrawn, expired or retired claims the email carries: the email is held.
                            "withdrawn": rec.get("withdrawn_ids", []),
                            # Which approved text the check used: the live set's sha256 and age, or the pack's.
                            "set": rec.get("approved_set") or {"source": "pack", "sha256": pack_identity(pack)["hash"]},
                            # Only when the email quotes an earlier message: what was treated as quoted.
                            **({"quoted": rec["quoted"]} if rec.get("quoted") else {})},
        "reasons": reasons,
        # Only when a flag question (`flag_if_true`) passed its cut-off: the email's route is unchanged
        # (a flagged email can be a sent one) and each flag names the queue that reviews it afterwards.
        **({"flags": rec["flags"]} if rec.get("flags") else {}),
        # Only when the email carried a draft reference: the reference, how the email compared with its
        # registration (unchanged, added, changed, expired, other_sender, ...) and the registration's check_id.
        **({"registration": rec["registration"]} if rec.get("registration") else {}),
        "outcome": rec.get("outcome"), "route": rec.get("route"),
        "decided_by": {"type": "gateway"},
    }


def decision_record(event: str, hold: Held, actor: dict | str) -> dict:
    """A decision on a stored email: a reviewer's `released`, `returned`, `rejected` or
    `return_confirmed`, or the rep's `appealed` (decided_by.decision says which)."""
    r = hold.record or {}
    who = actor if isinstance(actor, dict) else {"type": "officer", "label": str(actor)}
    who = {("actor" if k == "type" else k): v for k, v in who.items()
           if k in ("type", "oid", "upn", "name", "app_id", "label", "asserted_officer", "asserted_rep") and v}
    return {
        "schema": SCHEMA, "event": event, "at": now(),
        "message_id_sha256": message_hash(r.get("message_id")), "check_id": r.get("check_id"), "hold_id": hold.id,
        "route": hold.queue,
        "decided_by": {"type": "rep" if event == "appealed" else "reviewer", **who, "decision": event},
    }


# ---------------------------------------------------------------- stores

def _name(event: dict) -> str:
    ref = (event.get("registration") or {}).get("ref")
    key = event.get("message_id_sha256") or (f"ref-{ref}" if ref else "no-message-id")
    stamp = event["at"].replace("-", "").replace(":", "")
    return f"{key}/{stamp}-{event['event']}-{(event.get('check_id') or '')[:8]}-{uuid.uuid4().hex[:8]}.json"


class MemoryAudit:
    def __init__(self) -> None:
        self.items: dict[str, dict] = {}

    def append(self, event: dict) -> str:
        name = _name(event)
        self.items[name] = json.loads(json.dumps(event))
        return name

    def find(self, key: str) -> list[dict]:
        return [self.items[n] for n in sorted(self.items) if n.startswith(f"{key}/")]


class FileAudit:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def append(self, event: dict) -> str:
        name = _name(event)
        p = self.root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(p, "x") as f:          # never overwrite
                f.write(json.dumps(event, indent=1))
        except OSError as e:
            raise AuditWriteError(f"{type(e).__name__}: {e}") from e
        return name

    def find(self, key: str) -> list[dict]:
        folder = self.root / key
        return [json.loads(p.read_text()) for p in sorted(folder.glob("*.json"))] if folder.is_dir() else []


class AzureAudit:
    """Blob container `audit` (AUDIT_CONTAINER), with a time-based immutability policy set in
    infra/modules/gateway.bicep: a written record can't be overwritten or deleted while it holds."""

    def __init__(self, account_url: str, container=None, credential=None, name: str = "audit") -> None:
        if container is None:
            from azure.identity import DefaultAzureCredential
            from azure.storage.blob import BlobServiceClient
            container = BlobServiceClient(account_url, credential=credential or DefaultAzureCredential()) \
                .get_container_client(name)
        self.container = container

    def append(self, event: dict) -> str:
        name = _name(event)
        try:
            self.container.upload_blob(name, json.dumps(event).encode("utf-8"), overwrite=False)
        except Exception as e:  # SDK errors come in many types; any of them means 451 for a check
            raise AuditWriteError(f"{type(e).__name__}: {e}") from e
        return name

    def find(self, key: str) -> list[dict]:
        names = sorted(b.name for b in self.container.list_blobs(name_starts_with=f"{key}/"))
        return [json.loads(self.container.download_blob(n).readall()) for n in names]


def audit_from_env() -> MemoryAudit | FileAudit | AzureAudit | None:
    """AUDIT_STORE: azure (the hold store's account, container AUDIT_CONTAINER, default `audit`),
    file (AUDIT_DIR), memory, or off (local tests only). The default follows HOLD_STORE."""
    kind = os.environ.get("AUDIT_STORE") or ("azure" if os.environ.get("HOLD_STORE") == "azure" else "memory")
    if kind == "off":
        return None
    if kind == "azure":
        return AzureAudit(os.environ.get("AUDIT_BLOB_URL") or os.environ["HOLD_BLOB_URL"],
                          name=os.environ.get("AUDIT_CONTAINER", "audit"))
    if kind == "file":
        return FileAudit(os.environ.get("AUDIT_DIR", "audit"))
    if kind == "memory":
        return MemoryAudit()
    raise SystemExit(f"AUDIT_STORE must be azure, file, memory or off, not {kind!r}")
