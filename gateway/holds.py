"""Hold store: where held mail waits for a person.

Once the gateway answers 250, Exchange forgets the message. So a held message
is written to durable storage first, and only then does the gateway answer
250. If the write fails, the gateway answers 451 and Exchange keeps the
message queued and retries. Nothing is lost and nothing slips through.

Three stores share one interface:

- AzureHoldStore: the raw message in a blob, its state in a table row.
  Keyless, with the app's managed identity. Used in Azure.
- FileHoldStore: one folder per message on local disk. For development.
- MemoryHoldStore: a dict. For tests only; a restart loses everything.

A returned email is kept in the same store, already decided (`returned`), so
its rep can appeal it once: the appeal puts it back in the queue (`appeal`)
with the rep's question, where a reviewer releases it as written or confirms
the return. Same retention, same redacted reviewer view as a hold.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from gateway.files import write_atomically

if TYPE_CHECKING:
    from gateway.delivery import Delivery
    from gateway.notices import Notice, NoticeStore

log = logging.getLogger("gateway.holds")


class HoldWriteError(Exception):
    """The message could not be stored. The gateway answers 451."""


@dataclass
class Held:
    id: str
    queue: str
    mail_from: str
    rcpt_tos: list[str]
    content: bytes
    record: dict
    received: float = field(default_factory=time.time)
    decided_by: str | None = None
    decision: str | None = None

    def meta(self) -> dict:
        d = asdict(self)
        d.pop("content")
        return d


def _abandoned(h: "Held") -> bool:
    return h.decision in ("releasing", "returning") and \
        time.time() - float(h.record.get("claimed_at", 0)) > CLAIM_SECONDS


class HoldStore(Protocol):
    def put(self, queue: str, mail_from: str, rcpt_tos: list[str], content: bytes, record: dict,
            decision: str | None = None, decided_by: str | None = None) -> Held: ...
    def get(self, hold_id: str) -> Held: ...
    def pending(self, queue: str | None = None) -> list[Held]: ...
    def release(self, hold_id: str, officer: str, delivery: Delivery, detail: dict | None = None) -> Held: ...
    def reject(self, hold_id: str, officer: str) -> Held: ...
    def return_to_sender(self, hold_id: str, officer: str, reason: str, notices: NoticeStore,
                         detail: dict | None = None, pack: dict | None = None) -> tuple[Held, Notice]: ...
    def recent(self, limit: int = 100) -> list[Held]: ...
    def appeal(self, hold_id: str, rep: dict, question: str) -> Held: ...
    def by_message_id(self, message_id: str) -> list[Held]: ...
    def by_message_ids(self, message_ids: list[str]) -> dict[str, list[Held]]: ...


APPEAL_QUEUE = "appeal"
# A sent email with a flag (gateway/server.py _keep_flagged): decision `sent`, then `reviewed`.
FLAGGED_QUEUE = "flagged"


def norm_message_id(x: str | None) -> str:
    """A Message-ID without angle brackets and surrounding spaces, for comparing."""
    return (x or "").strip().strip("<>").strip()


def same_message_id(a: str | None, b: str | None) -> bool:
    """Two Message-IDs are the same with or without angle brackets and surrounding spaces."""
    return bool(norm_message_id(a)) and norm_message_id(a) == norm_message_id(b)


class AlreadyDecided(ValueError):
    """Someone decided this hold first. `held` is its current state."""

    def __init__(self, held: "Held"):
        super().__init__(f"{held.id} already {held.decision}")
        self.held = held


class NotAppealable(ValueError):
    """Only a returned email can be appealed, and only once. `why` is
    `already_appealed` or `not_returned`; `held` is its current state."""

    def __init__(self, held: "Held", why: str):
        super().__init__(f"{held.id} {why}")
        self.held, self.why = held, why


# A claim (releasing, returning) older than this is treated as abandoned: the
# process that took it stopped before it finished, so another may take it.
CLAIM_SECONDS = 300


def with_audit_header(content: bytes, value: str) -> bytes:
    """The message with the gateway's audit header set to `value`, everything
    else byte for byte."""
    from .delivery import _split_headers
    from .loopguard import AUDIT_HEADER
    fields, nl, body = _split_headers(content)
    kept = [raw for n, raw in fields if n.strip().lower() != AUDIT_HEADER.lower()]
    return nl.join(kept + [f"{AUDIT_HEADER}: {value}".encode()]) + nl + nl + body


def returned_findings(record: dict, pack: dict | None = None, every: bool = False) -> list[dict]:
    """The findings for the rep's notice, from a check's reasons, in the plain
    words the reviewer reads (checker/explain.py): with the pack, a model
    finding reads "A use the label doesn't include", not its scores.

    By default, the reasons that set the route, at most three. `every`, for a
    reviewer's return: every finding, the ones that set the route first, so a
    rep who fixes the medical question also fixes the changed safety text and
    isn't returned again for it."""
    from checker.explain import explain
    reasons = record.get("reasons") or []
    route = record.get("route")
    if every:
        picked = [r for r in reasons if r.get("route") == route] + \
                 [r for r in reasons if r.get("route") not in (route, "send")]
    else:
        picked = [r for r in reasons if r.get("route") == route] or reasons
    out, seen = [], set()
    for r in picked:
        e = explain(r, record, pack)
        key = e["title"]
        if not key or key in seen:
            continue
        seen.add(key)
        out.append({"flagged": key, "why": e["why"], "fix": e["fix"]})
    return out if every else out[:3]


class _Decisions:
    """Release, return and reject, shared by every store. Subclasses provide
    get, _save and _claim.

    A decision first claims the hold (decision `releasing` or `returning`), so
    two reviewers, or one double click, can't send it twice. If delivery fails
    the claim is undone and the hold is pending again."""

    def get(self, hold_id: str) -> Held:  # pragma: no cover - overridden
        raise NotImplementedError

    def _save(self, h: Held) -> None:  # pragma: no cover - overridden
        raise NotImplementedError

    def _claim(self, h: Held, claim: str, officer: str) -> Held:
        """Mark `h` as being decided, only if nobody else has. Raises AlreadyDecided."""
        cur = self.get(h.id)
        if cur.decision is not None and not _abandoned(cur):
            raise AlreadyDecided(cur)
        cur.decision, cur.decided_by = claim, officer
        cur.record["claimed_at"] = time.time()
        self._save(cur)
        return cur

    def _unclaim(self, h: Held) -> None:
        h.decision, h.decided_by = None, None
        h.record.pop("claimed_at", None)
        self._save(h)

    def release(self, hold_id: str, officer: str, delivery: Delivery, detail: dict | None = None) -> Held:
        h = self._claim(self.get(hold_id), "releasing", officer)
        try:
            delivery.deliver(h.mail_from, h.rcpt_tos, with_audit_header(h.content, f"released; id={h.id}"))
        except Exception:
            self._unclaim(h)
            raise
        h.decision, h.decided_by = "released", officer
        h.record.pop("claimed_at", None)
        if h.record.get("appeal"):
            h.record["appeal"]["outcome"] = "released"
        if detail is not None:
            h.record["decision"] = {**detail, "delivery": {"transport": type(delivery).__name__,
                                                           "reply": getattr(delivery, "last_reply", "")}}
        self._save(h)
        return h

    def return_to_sender(self, hold_id: str, officer: str, reason: str, notices: NoticeStore,
                         detail: dict | None = None, pack: dict | None = None) -> tuple[Held, Notice]:
        """Not sent. The rep gets the branded notice with the reviewer's reason,
        sent by the gateway's notice worker. Returns (hold, notice)."""
        if not reason or not reason.strip():
            raise ValueError("a reason is required to return an email")
        h = self._claim(self.get(hold_id), "returning", officer)
        try:
            n = notices.put("returned", h.mail_from, h.rcpt_tos, h.content, {
                "check_id": h.record.get("check_id", h.id), "message_id": h.record.get("message_id"),
                "route": h.record.get("route", h.queue),
                "pack": h.record.get("pack", ""), "pack_version": h.record.get("pack_version", ""),
                "findings": returned_findings(h.record, pack, every=True), "reviewer_note": reason.strip(), "hold_id": h.id,
                # The rep asked for this review: the notice says the return is confirmed, with the answer.
                **({"appeal_confirmed": True} if h.record.get("appeal") else {})})
        except Exception:
            self._unclaim(h)
            raise
        h.decision, h.decided_by = "returned", officer
        h.record.pop("claimed_at", None)
        if h.record.get("appeal"):
            h.record["appeal"]["outcome"] = "return_confirmed"
        h.record["decision"] = {**(detail or {}), "notice_id": n.id}
        self._save(h)
        return h, n

    def confirm_return(self, hold_id: str, officer: str, reason: str, notices: NoticeStore,
                       detail: dict | None = None, pack: dict | None = None) -> tuple[Held, Notice]:
        """An appeal answered no: the email stays returned and the rep gets a notice
        with the reviewer's answer. Only for an email in the appeal queue."""
        h = self.get(hold_id)
        if h.queue != APPEAL_QUEUE or not h.record.get("appeal"):
            raise NotAppealable(h, "not_appealed")
        return self.return_to_sender(hold_id, officer, reason, notices, detail, pack)

    def appeal(self, hold_id: str, rep: dict, question: str) -> Held:
        """The rep disagrees with a return: returned -> pending, in the appeal
        queue, with the rep's question. Once per email. What it was returned
        with (who, when, the reviewer's reason) is kept in `record.appeal.returned`."""
        q = (question or "").strip()
        if not q:
            raise ValueError("a question is required to appeal")
        cur = self.get(hold_id)
        if cur.record.get("appeal"):
            raise NotAppealable(cur, "already_appealed")
        if cur.decision != "returned":
            raise NotAppealable(cur, "not_returned")
        cur.record["appeal"] = {"question": q, "at": time.time(), "by": rep,
                                "returned": {"queue": cur.queue, "by": cur.decided_by,
                                             "decision": cur.record.pop("decision", None),
                                             "by_check": cur.record.get("returned_by") == "check"}}
        cur.queue, cur.decision, cur.decided_by = APPEAL_QUEUE, None, None
        self._save_if_unchanged(cur)
        return cur

    def review_flagged(self, hold_id: str, review: dict) -> Held:
        """A reviewer has read a flagged sent email: sent -> reviewed, with who, when, an optional note
        and an optional follow-up question for the rep (`record.review`). Once per email."""
        cur = self.get(hold_id)
        if cur.queue != FLAGGED_QUEUE:
            raise KeyError(hold_id)
        if cur.decision != "sent":
            raise AlreadyDecided(cur)
        cur.decision, cur.decided_by = "reviewed", str((review.get("by") or {}).get("label") or "")
        cur.record["review"] = review
        replace = getattr(self, "_replace_if_unchanged", None)   # Azure: ETag-conditional
        if replace is None:
            self._save(cur)
        elif not replace(cur):
            raise AlreadyDecided(self.get(hold_id))
        return cur

    def _save_if_unchanged(self, h: Held) -> None:
        """Save `h` only if nobody changed it since it was read; NotAppealable if
        someone did. The memory and file stores hold a lock around the read instead."""
        self._save(h)

    def by_message_id(self, message_id: str) -> list[Held]:
        """Every stored email with this Message-ID, oldest first."""
        return [h for h in self.recent(100000) if same_message_id(h.record.get("message_id"), message_id)]

    def by_message_ids(self, message_ids: list[str]) -> dict[str, list[Held]]:
        """The stored emails for several Message-IDs in one pass, keyed by norm_message_id, oldest first."""
        want = {norm_message_id(m) for m in message_ids} - {""}
        out: dict[str, list[Held]] = {}
        for h in self.recent(100000):
            k = norm_message_id(h.record.get("message_id"))
            if k in want:
                out.setdefault(k, []).append(h)
        return out

    def reject(self, hold_id: str, officer: str) -> Held:
        h = self.get(hold_id)
        if h.decision is not None:
            raise AlreadyDecided(h)
        h.decision, h.decided_by = "rejected", officer
        self._save(h)
        return h

    def reveal(self, hold_id: str, officer: str, reason: str) -> bytes:
        """The original message, for the rare review that needs it. Every reveal
        is recorded on the hold (who, when, why) and logged."""
        if not reason.strip():
            raise ValueError("a reason is required to reveal the original")
        h = self.get(hold_id)
        h.record.setdefault("reveals", []).append({"by": officer, "at": time.time(), "reason": reason})
        self._save(h)
        log.warning("hold %s original revealed to %s: %s", hold_id, officer, reason)
        return h.content


class MemoryHoldStore(_Decisions):
    def __init__(self) -> None:
        self._items: dict[str, Held] = {}
        self._lock = threading.Lock()

    def _claim(self, h: Held, claim: str, officer: str) -> Held:
        with self._lock:
            return super()._claim(h, claim, officer)

    def appeal(self, hold_id: str, rep: dict, question: str) -> Held:
        with self._lock:
            return super().appeal(hold_id, rep, question)

    def recent(self, limit: int = 100) -> list[Held]:
        return sorted(self._items.values(), key=lambda h: h.received)[-limit:]

    def archive(self, hold_id: str) -> str:
        h = self._items.pop(hold_id)
        self.archived = getattr(self, "archived", {})
        self.archived[hold_id] = h
        return f"memory:{hold_id}"

    def put(self, queue: str, mail_from: str, rcpt_tos: list[str], content: bytes, record: dict,
            decision: str | None = None, decided_by: str | None = None) -> Held:
        h = Held(str(uuid.uuid4()), queue, mail_from, list(rcpt_tos), content, record,
                 decision=decision, decided_by=decided_by)
        self._items[h.id] = h
        return h

    def get(self, hold_id: str) -> Held:
        return self._items[hold_id]

    def _save(self, h: Held) -> None:
        self._items[h.id] = h

    def pending(self, queue: str | None = None) -> list[Held]:
        return [h for h in self._items.values() if h.decision is None and (queue is None or h.queue == queue)]


_FILE_LOCK = threading.Lock()


class FileHoldStore(_Decisions):
    """<root>/<id>/message.eml and <root>/<id>/meta.json. The message is
    written first and fsynced; meta.json appearing marks the hold as stored."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def put(self, queue: str, mail_from: str, rcpt_tos: list[str], content: bytes, record: dict,
            decision: str | None = None, decided_by: str | None = None) -> Held:
        h = Held(str(uuid.uuid4()), queue, mail_from, list(rcpt_tos), content, record,
                 decision=decision, decided_by=decided_by)
        try:
            d = self.root / h.id
            d.mkdir()
            write_atomically(d / "message.eml", content)
            write_atomically(d / "meta.json", json.dumps(h.meta()).encode())
        except OSError as e:
            raise HoldWriteError(str(e)) from e
        return h

    def get(self, hold_id: str) -> Held:
        d = self.root / hold_id
        meta = json.loads((d / "meta.json").read_text())
        return Held(content=(d / "message.eml").read_bytes(), **meta)

    def _save(self, h: Held) -> None:
        write_atomically(self.root / h.id / "meta.json", json.dumps(h.meta()).encode())

    def _claim(self, h: Held, claim: str, officer: str) -> Held:
        # One process per folder (development), so a thread lock is enough.
        with _FILE_LOCK:
            return super()._claim(h, claim, officer)

    def appeal(self, hold_id: str, rep: dict, question: str) -> Held:
        with _FILE_LOCK:
            return super().appeal(hold_id, rep, question)

    def recent(self, limit: int = 100) -> list[Held]:
        out = [self.get(m.parent.name) for m in self.root.glob("*/meta.json")]
        return sorted(out, key=lambda h: h.received)[-limit:]

    def archive(self, hold_id: str) -> str:
        """Out of the live store, kept: <root>/_archive/<id>/."""
        src = self.root / hold_id
        if not (src / "meta.json").exists():
            raise KeyError(hold_id)
        dest = self.root / "_archive" / hold_id
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.replace(src, dest)
        return str(dest)

    def pending(self, queue: str | None = None) -> list[Held]:
        out = []
        for m in sorted(self.root.glob("*/meta.json")):
            h = self.get(m.parent.name)
            if h.decision is None and (queue is None or h.queue == queue):
                out.append(h)
        return sorted(out, key=lambda h: h.received)


class AzureHoldStore(_Decisions):
    """Blob container `holds` for the raw message, table `holds` for state.

    The blob is written first. The table row is written second, and its
    presence marks the hold as stored. A blob without a row is an orphan from a
    failed write: the gateway answered 451, so Exchange will send it again.
    """

    def __init__(self, account_url: str, table_url: str | None = None, credential=None,
                 container=None, table=None, name: str = "holds") -> None:
        if container is None or table is None:
            from azure.data.tables import TableServiceClient
            from azure.identity import DefaultAzureCredential
            from azure.storage.blob import BlobServiceClient
            credential = credential or DefaultAzureCredential()
            table_url = table_url or account_url.replace(".blob.", ".table.")
            container = BlobServiceClient(account_url, credential=credential).get_container_client(name)
            table = TableServiceClient(table_url, credential=credential).get_table_client(name)
        self.container, self.table = container, table

    @staticmethod
    def _entity(h: Held) -> dict:
        return {"PartitionKey": "hold", "RowKey": h.id, "queue": h.queue, "mail_from": h.mail_from,
                "rcpt_tos": json.dumps(h.rcpt_tos), "record": json.dumps(h.record),
                "received": h.received, "decided_by": h.decided_by or "", "decision": h.decision or ""}

    def put(self, queue: str, mail_from: str, rcpt_tos: list[str], content: bytes, record: dict,
            decision: str | None = None, decided_by: str | None = None) -> Held:
        h = Held(str(uuid.uuid4()), queue, mail_from, list(rcpt_tos), content, record,
                 decision=decision, decided_by=decided_by)
        try:
            self.container.upload_blob(f"{h.id}.eml", content, overwrite=False)
            self.table.create_entity(self._entity(h))
        except Exception as e:  # SDK errors come in many types; any of them means 451
            raise HoldWriteError(f"{type(e).__name__}: {e}") from e
        return h

    def _from_entity(self, e: dict, content: bytes | None = None) -> Held:
        if content is None:
            content = self.container.download_blob(f"{e['RowKey']}.eml").readall()
        h = Held(e["RowKey"], e["queue"], e["mail_from"], json.loads(e["rcpt_tos"]), content,
                 json.loads(e["record"]), float(e["received"]), e.get("decided_by") or None,
                 e.get("decision") or None)
        h._etag = (getattr(e, "metadata", None) or {}).get("etag")  # type: ignore[attr-defined]
        return h

    def _claim(self, h: Held, claim: str, officer: str) -> Held:
        """An ETag-conditional update: if another reviewer changed the row since
        we read it, theirs wins and this one gets AlreadyDecided."""
        cur = self.get(h.id)
        if cur.decision is not None and not _abandoned(cur):
            raise AlreadyDecided(cur)
        cur.decision, cur.decided_by = claim, officer
        cur.record["claimed_at"] = time.time()
        if not self._replace_if_unchanged(cur):
            raise AlreadyDecided(self.get(h.id))
        return cur

    def _replace_if_unchanged(self, cur: Held) -> bool:
        """An ETag-conditional replace. False if the row changed since `cur` was read."""
        etag = getattr(cur, "_etag", None)
        if etag is None:   # test doubles without ETags
            self._save(cur)
            return True
        from azure.core import MatchConditions
        from azure.core.exceptions import HttpResponseError
        from azure.data.tables import UpdateMode
        try:
            self.table.update_entity(self._entity(cur), mode=UpdateMode.REPLACE, etag=etag,
                                     match_condition=MatchConditions.IfNotModified)
        except HttpResponseError:
            return False
        return True

    def _save_if_unchanged(self, h: Held) -> None:
        if not self._replace_if_unchanged(h):
            raise NotAppealable(self.get(h.id), "already_appealed")

    def by_message_id(self, message_id: str) -> list[Held]:
        """Reads the rows only; the original is downloaded for the matches."""
        rows = [e for e in self.table.query_entities("PartitionKey eq 'hold'")
                if same_message_id(json.loads(e.get("record") or "{}").get("message_id"), message_id)]
        rows.sort(key=lambda e: float(e["received"]))
        return [self._from_entity(e) for e in rows]

    def by_message_ids(self, message_ids: list[str]) -> dict[str, list[Held]]:
        """One query over the rows; the original is downloaded for the matches only."""
        want = {norm_message_id(m) for m in message_ids} - {""}
        rows = [(norm_message_id(json.loads(e.get("record") or "{}").get("message_id")), e)
                for e in self.table.query_entities("PartitionKey eq 'hold'")]
        out: dict[str, list[Held]] = {}
        for k, e in sorted(((k, e) for k, e in rows if k in want), key=lambda x: float(x[1]["received"])):
            out.setdefault(k, []).append(self._from_entity(e))
        return out

    def archive(self, hold_id: str) -> str:
        """Out of the live store, kept in the same private storage: the original
        to archive/<id>.eml and the full row to archive/<id>.json, then the row
        and the live blob are removed. Copies are written before anything is removed."""
        e = self.table.get_entity("hold", hold_id)
        content = self.container.download_blob(f"{hold_id}.eml").readall()
        row = {k: v for k, v in dict(e).items()}
        self.container.upload_blob(f"archive/{hold_id}.eml", content, overwrite=True)
        self.container.upload_blob(f"archive/{hold_id}.json", json.dumps(row, default=str).encode(), overwrite=True)
        self.table.delete_entity("hold", hold_id)
        self.container.delete_blob(f"{hold_id}.eml")
        return f"holds/archive/{hold_id}"

    def recent(self, limit: int = 100) -> list[Held]:
        rows = list(self.table.query_entities("PartitionKey eq 'hold'"))
        rows.sort(key=lambda e: float(e["received"]))
        return [self._from_entity(e) for e in rows[-limit:]]

    def get(self, hold_id: str) -> Held:
        return self._from_entity(self.table.get_entity("hold", hold_id))

    def _save(self, h: Held) -> None:
        self.table.upsert_entity(self._entity(h))

    def pending(self, queue: str | None = None) -> list[Held]:
        rows = self.table.query_entities("PartitionKey eq 'hold' and decision eq ''")
        return sorted((self._from_entity(e) for e in rows if queue is None or e["queue"] == queue),
                      key=lambda h: h.received)


def store_from_env() -> HoldStore:
    kind = os.environ.get("HOLD_STORE", "memory")
    if kind == "memory":
        return MemoryHoldStore()
    if kind == "file":
        return FileHoldStore(os.environ.get("HOLD_DIR", "./holds"))
    if kind == "azure":
        return AzureHoldStore(os.environ["HOLD_BLOB_URL"], os.environ.get("HOLD_TABLE_URL"))
    raise SystemExit(f"HOLD_STORE must be memory, file or azure, not {kind!r}")
