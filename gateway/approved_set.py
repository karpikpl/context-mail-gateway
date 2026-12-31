"""Approved text from a service, with a version check: the approved set.

A pack's approved.json is fixed when the pack is built. With APPROVED_SET_URL set, the gateway loads
its approved blocks from a service instead (for example the company's claims or content library).
Every APPROVED_SET_POLL_SECONDS (default 30) it sends the version it holds, the set's SHA-256; the
service answers 304 (unchanged) or the new set. A claim the company withdraws stops counting as
approved text at the next version check after the service drops it, with no pack rebuild. The pack still
supplies the questions, cut-offs, notices and approved images. Contract and example: docs/approved-set.md.

    GET <APPROVED_SET_URL>
    X-Gateway-Key: <key>            from Key Vault (APPROVED_SET_KEY_SECRET_URI) or APPROVED_SET_KEY
    If-None-Match: "<sha256>"       after the first load
    200 {"sha256": "...", "blocks": [{"id", "kind", "text", "name"}, ...], "data_version": "..."}
    304 unchanged

The gateway recomputes the SHA-256 of the blocks (canonical JSON: each block's id, kind, text and
name, a missing name read as "", keys sorted, no spaces, UTF-8) and keeps the last good set when a response is wrong, empty or
fails. The key is never logged.

Fail closed: while no set has been confirmed for APPROVED_SET_MAX_AGE_SECONDS (default 300), or
before the first load, an email that matches an approved block (from the last set, or the pack's
approved.json before the first) gets 451 and Exchange retries it. A stale set could still hold a
claim the company has withdrawn. Email with no approved text is checked as usual.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass

from checker.approved import Block

log = logging.getLogger(__name__)
KINDS = {"claim", "safety", "template"}


def canonical_sha256(blocks: list[dict]) -> str:
    canon = [{"id": b["id"], "kind": b["kind"], "text": b["text"], "name": b.get("name") or ""} for b in blocks]
    return hashlib.sha256(json.dumps(canon, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
                          .encode("utf-8")).hexdigest()


class BadSet(ValueError):
    pass


@dataclass(frozen=True)
class ApprovedSet:
    blocks: tuple[Block, ...]
    sha256: str
    data_version: str


def parse(body: bytes) -> ApprovedSet:
    """Validate a 200 response. Anything wrong raises BadSet and the last good set stays."""
    try:
        d = json.loads(body)
    except ValueError as e:
        raise BadSet("not JSON") from e
    raw = d.get("blocks") if isinstance(d, dict) else None
    if not isinstance(raw, list) or not raw:
        raise BadSet("no blocks")
    for b in raw:
        if not (isinstance(b, dict) and all(isinstance(b.get(k), str) for k in ("id", "kind", "text"))
                and isinstance(b.get("name", ""), str) and b["text"].strip() and b["kind"] in KINDS):
            raise BadSet("a block without a string id, kind and text, or of an unknown kind")
    sha = canonical_sha256(raw)
    if d.get("sha256") != sha:
        raise BadSet("sha256 doesn't match the blocks")
    return ApprovedSet(tuple(Block(b["id"], b["kind"], b["text"], b.get("name") or "") for b in raw), sha,
                       str(d.get("data_version") or ""))


class ApprovedSource:
    def __init__(self, url: str, key: Callable[[], str], poll: float = 30.0, max_age: float = 300.0,
                 get=None, clock=time.monotonic, timeout: float = 10.0):
        self.url, self.key, self.poll, self.max_age, self.timeout = url, key, poll, max_age, timeout
        self._get = get or self._http_get
        self._clock = clock
        self._lock = threading.Lock()
        self._set: ApprovedSet | None = None
        self._confirmed: float | None = None   # clock time of the last 200 or 304

    def _http_get(self, headers: dict) -> tuple[int, bytes]:
        req = urllib.request.Request(self.url, headers=headers)  # noqa: S310 (https, checked in source_from_env)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:  # noqa: S310 (a configured https URL)
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, b""

    def refresh(self) -> bool:
        """Ask once. True when the set is confirmed current (new or unchanged)."""
        with self._lock:
            current = self._set
        headers = {"X-Gateway-Key": self.key(), "Accept": "application/json"}
        if current is not None:
            headers["If-None-Match"] = f'"{current.sha256}"'
        try:
            status, body = self._get(headers)
            if status == 304 and current is not None:
                new = current
            elif status == 200:
                new = parse(body)
            else:
                raise BadSet(f"HTTP {status}")
        except Exception as e:  # noqa: BLE001 (network, TLS, a bad body: keep the last good set)
            log.warning("approved set not refreshed: %s", f"{type(e).__name__}: {e}"[:200])
            return False
        with self._lock:
            changed = current is None or new.sha256 != current.sha256
            self._set, self._confirmed = new, self._clock()
        if changed:
            log.info("approved set loaded: %d blocks, sha256 %s, data version %s",
                     len(new.blocks), new.sha256[:12], new.data_version)
        return True

    def current(self) -> tuple[ApprovedSet | None, bool]:
        """(the last good set or None, whether it was confirmed within max_age)."""
        with self._lock:
            s, at = self._set, self._confirmed
        return s, at is not None and self._clock() - at <= self.max_age

    def info(self) -> dict:
        """For the audit record: which set this check used, and how recently it was confirmed."""
        with self._lock:
            s, at = self._set, self._confirmed
        age = None if at is None else round(self._clock() - at, 1)
        return {"source": "service", "sha256": s.sha256 if s else None, "data_version": s.data_version if s else None,
                "blocks": len(s.blocks) if s else 0, "confirmed_seconds_ago": age,
                "fresh": age is not None and age <= self.max_age}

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
    if not url.startswith("https://") and os.environ.get("APPROVED_SET_ALLOW_HTTP") != "1":
        raise SystemExit("APPROVED_SET_URL must be https (APPROVED_SET_ALLOW_HTTP=1 for local tests)")
    uri = os.environ.get("APPROVED_SET_KEY_SECRET_URI", "").strip()
    if uri:
        from .delivery import SecretToken
        key: Callable[[], str] = SecretToken(uri, ttl=float(os.environ.get("APPROVED_SET_KEY_TTL", "300")))
    elif os.environ.get("APPROVED_SET_KEY"):
        value = os.environ["APPROVED_SET_KEY"]
        key = lambda: value  # noqa: E731
    else:
        raise SystemExit("APPROVED_SET_URL needs APPROVED_SET_KEY_SECRET_URI (Key Vault) or APPROVED_SET_KEY")
    return ApprovedSource(url, key, poll=float(os.environ.get("APPROVED_SET_POLL_SECONDS", "30")),
                          max_age=float(os.environ.get("APPROVED_SET_MAX_AGE_SECONDS", "300")))
