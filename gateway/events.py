"""Events to a CRM: one for every email the gateway checks, and one for every later decision on it.

A CRM that keeps its users' email with their customers can ask for an event per email:

    EVENTS_URL=https://crm.example/api/gateway/events   EVENTS_KEY=<shared key>

The event says what happened to the email and carries no text from it and no address:

- `sender` and `recipients` are HMAC-SHA256 fingerprints of the addresses under the shared key.
  The CRM fingerprints its own contacts with the same key and keeps an event only when a
  recipient is one of them, so a person's private email never reaches the CRM in a form it can read.
- `status`, `reasons`, `reviewer_note`, `appeal` and `follow_up` are what the sender may read
  about their own email: the same view as the officer API's GET /api/mine.
- `flags` (question, queue, probability), `outcome`, `route`, the draft reference when the email
  had one, the Message-ID, the check ID and the hold ID.
- `mailer`: the X-Mailer or User-Agent header, cut to 100 characters, so the CRM can say which
  client sent it.

Each request is signed: header `X-Gateway-Signature: t=<unix time>,v1=<hex>`, HMAC-SHA256 over
"<t>.<body>" with a key derived from the shared key. Fingerprints use another derived key, so a
fingerprint can't be used to forge a signature.

Events go from a queue in memory, in order, by a worker thread, with retries and back-off for
EVENTS_RETRY_HOURS (default 24). Nothing about an email waits for an event: a CRM that is down
never delays, stops or changes mail, and the audit record stays the durable record of every check.
The queue holds at most EVENTS_QUEUE_MAX events (default 10,000); past that the oldest is dropped and
logged. A restart loses events still in the queue.

With telemetry on, each POST is a span in the trace of the email or decision that queued it, and
carries that trace's `traceparent` header, so the CRM's own telemetry can join it.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import deque

from . import telemetry

log = logging.getLogger("gateway.events")

VERSION = 2
MAX_MAILER = 100


def _derive(key: bytes, purpose: str) -> bytes:
    return hmac.new(key, purpose.encode("ascii"), hashlib.sha256).digest()


def address_fingerprint(key: bytes, address: str | None) -> str | None:
    """HMAC-SHA256 of the address, trimmed and lower-cased, under the fingerprint key."""
    a = (address or "").strip().strip("<>").strip().lower()
    if not a:
        return None
    return hmac.new(_derive(key, "address-fingerprint"), a.encode("utf-8"), hashlib.sha256).hexdigest()


def signature(key: bytes, t: int, body: bytes) -> str:
    return hmac.new(_derive(key, "event-signature"), f"{t}.".encode("ascii") + body, hashlib.sha256).hexdigest()


def mailer(msg) -> str | None:
    value = str(msg.get("X-Mailer") or msg.get("User-Agent") or "").strip()
    return " ".join(value.split())[:MAX_MAILER] or None


def _iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


class EventSink:
    """Builds, signs and posts events. `post` is for tests: (url, body, headers) -> HTTP status."""

    def __init__(self, url: str, key: bytes, post=None, retry_hours: float = 24.0, queue_max: int = 10_000,
                 start: bool = True, clock=time.time):
        if not key:
            raise ValueError("an events key is required")
        self.url, self.key = url, key
        self._post = post or self._http_post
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
        """`view`: the sender's view of the email (gateway/officer.py mine_view, or a sent one)."""
        fps = sorted({f for f in (address_fingerprint(self.key, r) for r in rcpt_tos) if f})
        return {"v": VERSION, "event_id": str(uuid.uuid4()), "at": _iso(self.clock()), "kind": kind,
                "check_id": check_id, "message_id": view.get("message_id"), "hold_id": view.get("id"),
                "sender": address_fingerprint(self.key, mail_from), "recipients": fps,
                "outcome": outcome, "route": route, "status": view.get("status"),
                "flags": [{"question": f.get("question"), "queue": f.get("queue"), "p": f.get("p")}
                          for f in flags or [] if isinstance(f, dict)],
                "reasons": view.get("reasons") or [], "returned_by": view.get("returned_by"),
                "reviewer_note": view.get("reviewer_note"), "appeal": view.get("appeal"),
                "follow_up": view.get("follow_up"), "decided_at": view.get("decided_at"),
                "ref": ref, "mailer": mailer_value}

    def emit(self, event: dict) -> None:
        """Queue an event. Never raises: an event is never a reason to fail an email."""
        try:
            with self._lock:
                if len(self.queue) >= self.queue_max:
                    old = self.queue.popleft()
                    self.dropped += 1
                    log.warning("event %s dropped: queue full", old["event"].get("event_id"))
                    telemetry.count("gateway.events", kind=old["event"].get("kind"), result="dropped")
                self.queue.append({"event": event, "first": self.clock(), "tries": 0, "next": 0.0,
                                   "trace": telemetry.carrier()})
            telemetry.count("gateway.events", kind=event.get("kind"), result="queued")
            self._wake.set()
        except Exception as e:   # noqa: BLE001
            log.warning("event not queued: %s", type(e).__name__)

    # ------------------------------------------------------------ sending

    def _http_post(self, url: str, body: bytes, headers: dict) -> int:
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")   # noqa: S310 (a configured https URL)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:   # noqa: S310
                return r.status
        except urllib.error.HTTPError as e:
            return e.code

    def send_one(self, event: dict, trace: dict | None = None) -> int:
        body = json.dumps(event, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        t = int(self.clock())
        headers = {"Content-Type": "application/json",
                   "X-Gateway-Signature": f"t={t},v1={signature(self.key, t, body)}"}
        with telemetry.linked("POST events", "CLIENT", trace, kind=event.get("kind"), event_id=event.get("event_id"),
                              check_id=event.get("check_id")) as span:
            status = self._post(self.url, body, {**headers, **span.inject()})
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
            except Exception as e:   # noqa: BLE001 (network errors come in many types)
                status, why = 0, type(e).__name__
            else:
                why = f"HTTP {status}"
            with self._lock:
                if 200 <= status < 300 or status in (400, 409, 422):
                    # Accepted, or refused for good (malformed for this CRM): retrying won't change it.
                    self.queue.popleft()
                    if status < 300:
                        self.sent += 1
                        done += 1
                        telemetry.count("gateway.events", kind=item["event"].get("kind"), result="sent")
                    else:
                        log.warning("event %s refused: %s", item["event"].get("event_id"), why)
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
    """EVENTS_URL and the key (EVENTS_KEY, or EVENTS_KEY_SECRET_URI for a Key Vault secret read with
    the managed identity). Off when EVENTS_URL is unset. A URL without a key stops the start."""
    url = os.environ.get("EVENTS_URL", "").strip()
    if not url:
        return None
    if not url.startswith("https://") and os.environ.get("EVENTS_ALLOW_HTTP") != "on":
        raise SystemExit("EVENTS_URL must be https (EVENTS_ALLOW_HTTP=on is for local tests only)")
    key = os.environ.get("EVENTS_KEY", "").strip()
    if not key and os.environ.get("EVENTS_KEY_SECRET_URI"):
        from .delivery import key_vault_secret
        key = key_vault_secret(os.environ["EVENTS_KEY_SECRET_URI"])["value"].strip()
    if not key:
        raise SystemExit("EVENTS_URL needs EVENTS_KEY or EVENTS_KEY_SECRET_URI")
    return EventSink(url, key.encode("utf-8"), retry_hours=float(os.environ.get("EVENTS_RETRY_HOURS", "24")),
                     queue_max=int(os.environ.get("EVENTS_QUEUE_MAX", "10000")))
