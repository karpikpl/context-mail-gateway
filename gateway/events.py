"""Events to a CRM: one for every email the gateway checks, and one for every later decision on it.

A CRM that keeps its users' email with their customers can ask for an event per email. The gateway
writes each event to an Azure Storage queue with its managed identity, and the CRM reads the queue
with its own. No app holds a key, and the gateway never calls the CRM:

    EVENTS_QUEUE_URL=https://<account>.queue.core.windows.net/cmg-events
    EVENTS_FINGERPRINT_KEY=https://<vault>.vault.azure.net/keys/address-fingerprint/<version>

The event says what happened to the email and carries no text from it and no address:

- `sender` and `recipients` are HMAC-SHA256 fingerprints of the addresses' SHA-256 digests, computed by
  Key Vault with an oct-HSM key (HS256) that never leaves the vault. The CRM asks the same key for its own contacts'
  fingerprints and keeps an event only when a recipient is one of them, so a person's private email
  never reaches the CRM in a form it can read.
- `status`, `reasons`, `reviewer_note`, `appeal` and `follow_up` are what the sender may read
  about their own email: the same view as the officer API's GET /api/mine.
- `flags` (question, queue, probability), `outcome`, `route`, the draft reference when the email
  had one, the Message-ID, the check ID and the hold ID.
- `mailer`: the X-Mailer or User-Agent header, cut to 100 characters, so the CRM can say which
  client sent it.
- `traceparent`: the trace of the email or decision, so the CRM's telemetry can join it.

Fingerprints are computed by the events worker thread, after the gateway has answered for the email,
never on the mail path, and kept per address for EVENTS_FINGERPRINT_TTL seconds (default 900).

Events go from a queue in memory, in order, by a worker thread, with retries and back-off for
EVENTS_RETRY_HOURS (default 24). Nothing about an email waits for an event: a queue that can't be
reached never delays, stops or changes mail, and the audit record stays the durable record of every
check. The memory queue holds at most EVENTS_QUEUE_MAX events (default 10,000); past that the oldest
is dropped and counted. A restart loses events still in memory. Messages in the Storage queue never
expire, so a CRM that is down reads them when it is back.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import threading
import time
import uuid
from collections import deque
from xml.sax.saxutils import escape

from . import telemetry

log = logging.getLogger("gateway.events")

VERSION = 3
MAX_MAILER = 100
STORAGE_SCOPE = "https://storage.azure.com/.default"
VAULT_SCOPE = "https://vault.azure.net/.default"


class EventNotSent(Exception):
    """The fingerprint or the queue write failed; the event stays in memory and is tried again."""


def normalise_address(address: str | None) -> str:
    return (address or "").strip().strip("<>").strip().lower()


def mailer(msg) -> str | None:
    value = str(msg.get("X-Mailer") or msg.get("User-Agent") or "").strip()
    return " ".join(value.split())[:MAX_MAILER] or None


def _iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64url(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


class _Tokens:
    """Entra tokens for the app's managed identity (DefaultAzureCredential caches and refreshes them)."""

    def __init__(self, scope: str):
        self.scope, self._cred = scope, None

    def __call__(self) -> str:
        if self._cred is None:
            from azure.identity import DefaultAzureCredential
            self._cred = DefaultAzureCredential()
        return self._cred.get_token(self.scope).token


class KeyVaultFingerprint:
    """An address's fingerprint: HMAC-SHA256, by Key Vault's `sign` with an oct-HSM key (HS256), of the
    address's SHA-256 digest, as hex. The key stays in the vault. `sign` is for tests: (digest) -> the MAC."""

    def __init__(self, key_id: str, ttl: float = 900.0, sign=None, clock=time.monotonic, cache_max: int = 10_000):
        self.key_id, self.ttl, self.clock, self.cache_max = key_id.rstrip("/"), ttl, clock, cache_max
        self._sign = sign or self._vault_sign
        self._cache: dict[str, tuple[float, str]] = {}
        self._lock = threading.Lock()
        self._token = _Tokens(VAULT_SCOPE)
        self._http = None

    def _vault_sign(self, data: bytes) -> bytes:
        import requests
        if self._http is None:
            self._http = requests.Session()
        r = self._http.post(f"{self.key_id}/sign?api-version=7.5", timeout=10,
                            headers={"Authorization": f"Bearer {self._token()}"},
                            json={"alg": "HS256", "value": _b64url(data)})
        if r.status_code != 200:
            raise EventNotSent(f"key vault sign HTTP {r.status_code}")
        return _unb64url(r.json()["value"])

    def __call__(self, address: str | None) -> str | None:
        a = normalise_address(address)
        if not a:
            return None
        now = self.clock()
        with self._lock:
            hit = self._cache.get(a)
        if hit is not None and now - hit[0] < self.ttl:
            telemetry.count("gateway.events.fingerprints", result="cached")
            return hit[1]
        with telemetry.child("fingerprint", "CLIENT", key="address-fingerprint") as span:
            try:
                # Key Vault's HS256 signs a 32-byte digest, so the MAC is over the address's SHA-256.
                fp = self._sign(hashlib.sha256(a.encode("utf-8")).digest()).hex()
            except Exception as e:
                span.error(type(e).__name__)
                telemetry.count("gateway.events.fingerprints", result="failed")
                raise EventNotSent(f"fingerprint not computed: {type(e).__name__}") from e
        telemetry.count("gateway.events.fingerprints", result="signed")
        with self._lock:
            if len(self._cache) >= self.cache_max:
                self._cache.clear()
            self._cache[a] = (now, fp)
        return fp


class StorageQueue:
    """Put Message on an Azure Storage queue with the app's identity (Storage Queue Data Message Sender).
    Messages never expire (messagettl=-1). `put` is for tests: (url, text, headers) -> HTTP status."""

    def __init__(self, url: str, put=None):
        self.url = url.rstrip("/")
        self._put = put or self._http_put
        self._token = _Tokens(STORAGE_SCOPE)
        self._http = None

    def _http_put(self, url: str, text: str, headers: dict) -> int:
        import requests
        if self._http is None:
            self._http = requests.Session()
        body = f"<QueueMessage><MessageText>{escape(text)}</MessageText></QueueMessage>"
        r = self._http.post(url, data=body.encode("utf-8"), timeout=10,
                            headers={**headers, "Authorization": f"Bearer {self._token()}",
                                     "x-ms-version": "2021-12-02", "Content-Type": "application/xml"})
        return r.status_code

    def send(self, event: dict) -> int:
        text = base64.b64encode(json.dumps(event, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).decode("ascii")
        return self._put(f"{self.url}/messages?messagettl=-1", text, {})


class EventSink:
    """Builds events, fingerprints their addresses and writes them to the queue, from a worker thread."""

    def __init__(self, queue: StorageQueue, fingerprint: KeyVaultFingerprint, retry_hours: float = 24.0,
                 queue_max: int = 10_000, start: bool = True, clock=time.time):
        self.out, self.fingerprint = queue, fingerprint
        self.retry_seconds = retry_hours * 3600
        self.queue: deque[dict] = deque()
        self.queue_max = queue_max
        self.clock = clock
        self.sent = 0
        self.dropped = 0
        self._wake = threading.Event()
        self._lock = threading.Lock()
        if start:
            threading.Thread(target=self._run, name="events", daemon=True).start()

    # ------------------------------------------------------------ building

    def build(self, kind: str, view: dict, mail_from: str | None, rcpt_tos: list[str], *, check_id: str | None = None,
              outcome: str | None = None, route: str | None = None, flags: list | None = None, ref: str | None = None,
              mailer_value: str | None = None) -> dict:
        """`view`: the sender's view of the email (gateway/officer.py mine_view, or a sent one). The addresses
        stay in memory under `_addresses` until the worker replaces them with fingerprints."""
        return {"v": VERSION, "event_id": str(uuid.uuid4()), "at": _iso(self.clock()), "kind": kind,
                "check_id": check_id, "message_id": view.get("message_id"), "hold_id": view.get("id"),
                "sender": None, "recipients": [],
                "outcome": outcome, "route": route, "status": view.get("status"),
                "flags": [{"question": f.get("question"), "queue": f.get("queue"), "p": f.get("p")}
                          for f in flags or [] if isinstance(f, dict)],
                "reasons": view.get("reasons") or [], "returned_by": view.get("returned_by"),
                "reviewer_note": view.get("reviewer_note"), "appeal": view.get("appeal"),
                "follow_up": view.get("follow_up"), "decided_at": view.get("decided_at"),
                "ref": ref, "mailer": mailer_value,
                "_addresses": {"sender": mail_from, "recipients": list(rcpt_tos or [])}}

    def seal(self, event: dict) -> dict:
        """The event as it leaves: fingerprints in place of the addresses. Raises EventNotSent."""
        addresses = event.get("_addresses") or {}
        out = {k: v for k, v in event.items() if k != "_addresses"}
        out["sender"] = self.fingerprint(addresses.get("sender"))
        out["recipients"] = sorted({f for f in (self.fingerprint(r) for r in addresses.get("recipients") or []) if f})
        return out

    def emit(self, event: dict) -> None:
        """Queue an event. Never raises: an event is never a reason to fail an email."""
        try:
            with self._lock:
                if len(self.queue) >= self.queue_max:
                    old = self.queue.popleft()
                    self.dropped += 1
                    log.warning("event %s dropped: memory queue full", old["event"].get("event_id"))
                    telemetry.count("gateway.events", kind=old["event"].get("kind"), result="dropped")
                self.queue.append({"event": event, "first": self.clock(), "tries": 0, "next": 0.0,
                                   "trace": telemetry.carrier()})
            telemetry.count("gateway.events", kind=event.get("kind"), result="queued")
            self._wake.set()
        except Exception as e:   # noqa: BLE001
            log.warning("event not queued: %s", type(e).__name__)

    # ------------------------------------------------------------ sending

    def send_one(self, event: dict, trace: dict | None = None) -> int:
        with telemetry.linked("enqueue event", "PRODUCER", trace, kind=event.get("kind"), event_id=event.get("event_id"),
                              check_id=event.get("check_id")) as span:
            sealed = self.seal(event)
            sealed["traceparent"] = span.inject().get("traceparent") or (trace or {}).get("traceparent")
            status = self.out.send(sealed)
            span.status(status)
            return status

    def drain(self) -> int:
        """Send what is due, in order. Returns how many were sent. Called by the worker, and by tests."""
        done = 0
        while True:
            with self._lock:
                if not self.queue or self.queue[0]["next"] > self.clock():
                    return done
                item = self.queue[0]
            try:
                status = self.send_one(item["event"], item.get("trace"))
            except EventNotSent as e:
                status, why = 0, str(e)
            except Exception as e:   # noqa: BLE001 (network errors come in many types)
                status, why = 0, type(e).__name__
            else:
                why = f"HTTP {status}"
            with self._lock:
                if 200 <= status < 300 or status in (400, 413):
                    # Written, or refused for good (malformed, too large): retrying won't change it.
                    self.queue.popleft()
                    if status < 300:
                        self.sent += 1
                        done += 1
                        telemetry.count("gateway.events", kind=item["event"].get("kind"), result="sent")
                    else:
                        self.dropped += 1
                        log.warning("event %s refused by the queue: %s", item["event"].get("event_id"), why)
                        telemetry.count("gateway.events", kind=item["event"].get("kind"), result="refused")
                    continue
                item["tries"] += 1
                if self.clock() - item["first"] > self.retry_seconds:
                    self.queue.popleft()
                    self.dropped += 1
                    log.warning("event %s given up after %d tries: %s", item["event"].get("event_id"), item["tries"], why)
                    telemetry.count("gateway.events", kind=item["event"].get("kind"), result="dropped")
                    continue
                telemetry.count("gateway.events", kind=item["event"].get("kind"), result="retry")
                item["next"] = self.clock() + min(300.0, 2.0 ** min(item["tries"], 9))
                log.info("event %s not sent (%s); try %d", item["event"].get("event_id"), why, item["tries"])
                return done

    def _run(self) -> None:
        while True:
            self._wake.wait(timeout=5.0)
            self._wake.clear()
            try:
                self.drain()
            except Exception:   # noqa: BLE001
                log.exception("events worker")


def sent_view(message_id: str | None) -> dict:
    """The sender's view of a sent email that the hold store doesn't keep."""
    return {"message_id": message_id, "status": "sent", "id": None, "reasons": [], "returned_by": None,
            "reviewer_note": None, "appeal": None, "follow_up": None, "decided_at": None}


def sink_from_env() -> EventSink | None:
    """EVENTS_QUEUE_URL and EVENTS_FINGERPRINT_KEY. Off when EVENTS_QUEUE_URL is unset; a queue without
    a key, or a URL that isn't https, stops the start."""
    url = os.environ.get("EVENTS_QUEUE_URL", "").strip()
    if not url:
        return None
    if not url.startswith("https://") and os.environ.get("EVENTS_ALLOW_HTTP") != "on":
        raise SystemExit("EVENTS_QUEUE_URL must be https (EVENTS_ALLOW_HTTP=on is for local tests only)")
    key = os.environ.get("EVENTS_FINGERPRINT_KEY", "").strip()
    if not key.startswith("https://"):
        raise SystemExit("EVENTS_QUEUE_URL needs EVENTS_FINGERPRINT_KEY, the Key Vault key's https ID")
    fp = KeyVaultFingerprint(key, ttl=float(os.environ.get("EVENTS_FINGERPRINT_TTL", "900")))
    return EventSink(StorageQueue(url), fp, retry_hours=float(os.environ.get("EVENTS_RETRY_HOURS", "24")),
                     queue_max=int(os.environ.get("EVENTS_QUEUE_MAX", "10000")))
