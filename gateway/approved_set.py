"""Approved text from a versioned store: the approved set.

A pack's approved.json is fixed when the pack is built. With APPROVED_SET_URL set, the gateway reads
its approved blocks from Azure Blob Storage instead, where the company's content system publishes
them (for example its claims library, each time its data changes). The pack still supplies the
questions, cut-offs, notices and approved images. Contract and example: docs/approved-set.md.

The store holds a small pointer, `current.json`, and the sets it points to:

    current.json          {"sha256", "data_version", "count", "set": "sets/<sha256>.json", "checked_at"}
    sets/<sha256>.json    {"sha256", "data_version", "blocks": [{"id", "kind", "text", "name"}, ...],
                           "withdrawn": [{"id", "text", "name", "since", "why"}, ...]}   (withdrawn: optional)

Every APPROVED_SET_POLL_SECONDS (default 30) the gateway sends the version of the pointer it holds
(If-None-Match with its ETag), signed in with its managed identity. 304: unchanged. 200: a new pointer;
when its sha256 differs from the set the gateway has, it reads that set, recomputes the SHA-256
(canonical JSON: each block's id, kind, text and name, a missing name read as "", keys sorted, no
spaces, UTF-8; with a withdrawn list, an object {"blocks", "withdrawn"} with each withdrawn entry's
id, text, name, since and why) and swaps it in. A wrong, empty or failed answer keeps the last good set.

Withdrawn text: claims whose approval has ended, with the date it ended when known.
An email that carries one, word for word or edited, is held for a person (checker/approved.py).

Fail closed: the publisher rewrites the pointer's `checked_at` at least every minute or so. When the
pointer hasn't been checked for APPROVED_SET_MAX_AGE_SECONDS (default 300), when the gateway hasn't
reached the store for that long, or before the first load, an email that matches an approved block
(from the last set, or the pack's approved.json before the first) gets 451 and Exchange retries it:
a stale set could still hold a claim the company has withdrawn. Email with no approved text is
checked as usual.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime

from checker.approved import Block, Withdrawn

log = logging.getLogger(__name__)
KINDS = {"claim", "safety", "template"}
WHY = {"withdrawn", "expired", "retired"}
STORAGE_SCOPE = "https://storage.azure.com/.default"
BLOB_API = "2023-11-03"


def canonical_sha256(blocks: list[dict], withdrawn: list[dict] | None = None) -> str:
    canon: list | dict = [{"id": b["id"], "kind": b["kind"], "text": b["text"], "name": b.get("name") or ""}
                          for b in blocks]
    if withdrawn:
        canon = {"blocks": canon,
                 "withdrawn": [{"id": w["id"], "text": w["text"], "name": w.get("name") or "",
                                "since": w.get("since") or "", "why": w.get("why") or "withdrawn"}
                               for w in withdrawn]}
    return hashlib.sha256(json.dumps(canon, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
                          .encode("utf-8")).hexdigest()


class BadSet(ValueError):
    pass


@dataclass(frozen=True)
class ApprovedSet:
    blocks: tuple[Block, ...]
    sha256: str
    data_version: str
    withdrawn: tuple[Withdrawn, ...] = ()


@dataclass(frozen=True)
class Pointer:
    sha256: str
    data_version: str
    set: str
    checked_at: float   # epoch seconds: when the publisher last compared the set with its data


def _json(body: bytes) -> dict:
    try:
        d = json.loads(body)
    except ValueError as e:
        raise BadSet("not JSON") from e
    if not isinstance(d, dict):
        raise BadSet("not a JSON object")
    return d


def parse_pointer(body: bytes) -> Pointer:
    d = _json(body)
    try:
        checked = datetime.fromisoformat(str(d["checked_at"])).timestamp()
        p = Pointer(str(d["sha256"]), str(d.get("data_version") or ""), str(d["set"]), checked)
    except (KeyError, ValueError) as e:
        raise BadSet("a pointer without sha256, set and checked_at") from e
    if len(p.sha256) != 64 or ".." in p.set or p.set.startswith("/") or "://" in p.set:
        raise BadSet("a pointer with a bad sha256 or set path")
    return p


def parse(body: bytes) -> ApprovedSet:
    """Validate a set. Anything wrong raises BadSet and the last good set stays."""
    d = _json(body)
    raw = d.get("blocks")
    if not isinstance(raw, list) or not raw:
        raise BadSet("no blocks")
    for b in raw:
        if not (isinstance(b, dict) and all(isinstance(b.get(k), str) for k in ("id", "kind", "text"))
                and isinstance(b.get("name", ""), str) and b["text"].strip() and b["kind"] in KINDS):
            raise BadSet("a block without a string id, kind and text, or of an unknown kind")
    gone = d.get("withdrawn") or []
    if not isinstance(gone, list):
        raise BadSet("withdrawn is not a list")
    for w in gone:
        if not (isinstance(w, dict) and all(isinstance(w.get(k), str) for k in ("id", "text"))
                and w["text"].strip() and isinstance(w.get("name", ""), str)
                and (w.get("why") or "withdrawn") in WHY and _date_or_empty(w.get("since"))):
            raise BadSet("a withdrawn entry without a string id and text, or with a bad since or why")
    sha = canonical_sha256(raw, gone)
    if d.get("sha256") != sha:
        raise BadSet("sha256 doesn't match the blocks")
    return ApprovedSet(tuple(Block(b["id"], b["kind"], b["text"], b.get("name") or "") for b in raw), sha,
                       str(d.get("data_version") or ""),
                       tuple(Withdrawn(w["id"], w["text"], w.get("name") or "", w.get("since") or "",
                                       w.get("why") or "withdrawn") for w in gone))


def _date_or_empty(v) -> bool:
    if v in (None, ""):
        return True
    if not isinstance(v, str):
        return False
    try:
        date.fromisoformat(v)
    except ValueError:
        return False
    return True


class ApprovedSource:
    def __init__(self, url: str, token: Callable[[], str] | None, poll: float = 30.0, max_age: float = 300.0,
                 get=None, clock=time.monotonic, wall=time.time, timeout: float = 10.0):
        self.url, self.token, self.poll, self.max_age, self.timeout = url, token, poll, max_age, timeout
        self._get = get or self._http_get
        self._clock, self._wall = clock, wall
        self._lock = threading.Lock()
        self._set: ApprovedSet | None = None
        self._pointer: Pointer | None = None
        self._etag: str | None = None
        self._reached: float | None = None   # clock time of the last answer from the store

    def _http_get(self, url: str, headers: dict) -> tuple[int, bytes, dict]:
        req = urllib.request.Request(url, headers=headers)  # noqa: S310 (https, checked in source_from_env)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:  # noqa: S310
                return r.status, r.read(), {k.lower(): v for k, v in r.headers.items()}
        except urllib.error.HTTPError as e:
            return e.code, b"", {}

    def _headers(self) -> dict:
        h = {"x-ms-version": BLOB_API, "Accept": "application/json"}
        if self.token is not None:
            h["Authorization"] = f"Bearer {self.token()}"
        return h

    def refresh(self) -> bool:
        """Check the version once. True when the store answered and the set is current."""
        with self._lock:
            current, etag = self._set, self._etag
        try:
            headers = self._headers()
            if etag and current is not None:
                headers["If-None-Match"] = etag
            status, body, rh = self._get(self.url, headers)
            if status == 304:
                with self._lock:
                    self._reached = self._clock()
                return True
            if status != 200:
                raise BadSet(f"pointer HTTP {status}")
            pointer = parse_pointer(body)
            new = current
            if current is None or pointer.sha256 != current.sha256:
                s_status, s_body, _ = self._get(urllib.parse.urljoin(self.url, pointer.set), self._headers())
                if s_status != 200:
                    raise BadSet(f"set HTTP {s_status}")
                new = parse(s_body)
                if new.sha256 != pointer.sha256:
                    raise BadSet("the set's sha256 isn't the pointer's")
        except Exception as e:  # noqa: BLE001 (network, sign-in, a bad body: keep the last good set)
            log.warning("approved set not refreshed: %s", f"{type(e).__name__}: {e}"[:200])
            return False
        with self._lock:
            changed = current is None or new.sha256 != current.sha256
            self._set, self._pointer, self._etag, self._reached = new, pointer, rh.get("etag"), self._clock()
        if changed:
            log.info("approved set loaded: %d blocks, %d withdrawn, sha256 %s, data version %s",
                     len(new.blocks), len(new.withdrawn), new.sha256[:12], new.data_version)
        return True

    def _fresh(self, pointer: Pointer | None, reached: float | None) -> bool:
        return (pointer is not None and reached is not None and self._clock() - reached <= self.max_age
                and self._wall() - pointer.checked_at <= self.max_age)

    def current(self) -> tuple[ApprovedSet | None, bool]:
        """(the last good set or None, whether it counts as current)."""
        with self._lock:
            s, p, r = self._set, self._pointer, self._reached
        return s, self._fresh(p, r)

    def info(self) -> dict:
        """For the audit record: which set this check used, and how recently it was confirmed."""
        with self._lock:
            s, p, r = self._set, self._pointer, self._reached
        return {"source": "store", "sha256": s.sha256 if s else None, "data_version": s.data_version if s else None,
                "blocks": len(s.blocks) if s else 0, "withdrawn": len(s.withdrawn) if s else 0,
                "checked_seconds_ago": None if p is None else round(self._wall() - p.checked_at, 1),
                "reached_seconds_ago": None if r is None else round(self._clock() - r, 1),
                "fresh": self._fresh(p, r)}

    def start(self) -> None:
        def loop():
            while True:
                time.sleep(self.poll)
                self.refresh()
        threading.Thread(target=loop, name="approved-set", daemon=True).start()


def source_from_env() -> ApprovedSource | None:
    url = os.environ.get("APPROVED_SET_URL", "").strip()
    if not url:
        return None
    host = urllib.parse.urlparse(url).hostname or ""
    if not url.startswith("https://") or not host.endswith(".blob.core.windows.net"):
        raise SystemExit("APPROVED_SET_URL must be an https Azure Blob Storage URL of the pointer, current.json")
    from azure.identity import DefaultAzureCredential
    credential = DefaultAzureCredential()
    return ApprovedSource(url, lambda: credential.get_token(STORAGE_SCOPE).token,
                          poll=float(os.environ.get("APPROVED_SET_POLL_SECONDS", "30")),
                          max_age=float(os.environ.get("APPROVED_SET_MAX_AGE_SECONDS", "300")))
