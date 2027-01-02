"""SMTP front of the gateway.

Exchange Online's outbound connector delivers here. For each message we run
the check and answer in the same SMTP session:

- send:   relay back to Exchange with an audit header, then 250
- return: in notice mode (the default), store the original and a pending
          notice, then 250; a worker emails the rep a branded notice with the
          original attached, over the relay or Graph. The email is also kept in
          the hold store as returned, so the rep can appeal it once. In ndr mode, 550 5.7.1
          with what was flagged, why and how to fix it, and Exchange bounces
          the message
- hold:   write it to durable storage, then 250. A person decides later.
          If the write fails, 451
- any failure in the check or the relay: 451 4.3.0. Exchange keeps the
  message queued and retries, so nothing goes out unchecked

An email with a draft reference ("Ref D-...") that matches its registration
unchanged is sent with no model call; the code checks still run. Added or
changed sentences are judged alone; anything else about a reference means
the whole check (gateway/drafts.py).

With EVENTS_QUEUE_URL set, every email's result goes to a CRM's queue as an event, after
the gateway has answered for it (gateway/events.py).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import ssl
import tempfile
import threading
import time
import uuid
from collections import deque
from email import message_from_bytes, policy
from email.message import EmailMessage

from aiosmtpd.controller import Controller
from aiosmtpd.smtp import TLSSetupException

from checker.check import Checker, Verdict
from checker.fingerprint import strip_ref
from checker.model import ModelUnavailable
from checker.notice import reject_line

from . import exo_cert, telemetry
from .delivery import DeliveryError, GraphRelay, MockDelivery, SecretToken, SmtpRelay, key_vault_secret
from .approved_set import source_from_env as approved_source_from_env
from .audit import AuditWriteError, audit_from_env, checked_record
from .drafts import drafts_from_env, resolve
from .events import mailer, sent_view, sink_from_env
from .holds import FLAGGED_QUEUE, HoldStore, HoldWriteError, MemoryHoldStore, returned_findings, store_from_env
from .loopguard import AUDIT_HEADER
from .notices import NoticeWriteError, service_from_env

log = logging.getLogger("gateway")

TEMPFAIL = "451 4.3.0 Compliance check unavailable, try again later"


class GatewayHandler:
    def __init__(self, checker: Checker, delivery, holds: HoldStore | None = None,
                 check_timeout: float = 30.0, allowed_tenant: str | None = None, notices=None,
                 exo_cert_mode: str = "off", audit=None, drafts=None, events=None):
        self.checker = checker
        self.events = events   # events to a CRM (gateway/events.py); None: off
        self.drafts = drafts   # registered drafts (gateway/drafts.py); None: every email is checked whole
        self.audit = audit
        self.exo_cert_mode = exo_cert_mode
        self.notices = notices
        self.delivery = delivery
        self.holds = holds if holds is not None else MemoryHoldStore()
        self.check_timeout = check_timeout
        self.allowed_tenant = allowed_tenant
        # The latest check records, for tests and eval/load.py. Bounded: a long-running gateway keeps
        # RECORDS_KEPT (default 1,000), never an ever-growing list. The durable record is the log.
        self.records: deque[dict] = deque(maxlen=int(os.environ.get("RECORDS_KEPT", "1000")))

    def handle_STARTTLS(self, server, session, envelope) -> bool:
        """After the handshake: did the client present Exchange Online's certificate?
        False makes aiosmtpd refuse every later command with 554."""
        if self.exo_cert_mode == "off":
            return True
        sslobj = (session.ssl or {}).get("ssl_object")
        asked = sslobj is not None and sslobj.context.verify_mode != ssl.CERT_NONE
        result = exo_cert.evaluate(sslobj, asked=asked)
        log.info("starttls %s", json.dumps({"peer": (session.peer or [None])[0], "exo_client_cert": self.exo_cert_mode,
                                            **result}))
        return self.exo_cert_mode != "require" or result["status"] == "valid"

    async def handle_exception(self, error: Exception) -> str:
        # A failed STARTTLS handshake (no shared cipher, an old TLS version, a
        # scanner) arrives here as TLSSetupException.
        if isinstance(error, TLSSetupException):
            cause = error.__cause__ or error
            log.warning("starttls failed: %s: %s", type(cause).__name__, str(cause)[:200])
            return f"500 Error: ({type(error).__name__}) {error}"
        # Anything else is ours. The detail goes to the log, not to the client,
        # and the answer is temporary, so Exchange keeps the message and retries.
        log.exception("smtp session error")
        return TEMPFAIL

    async def handle_DATA(self, server, session, envelope) -> str:
        """One email: check it, write the audit record, then send, return or hold it.

        Every path answers 250 only after the email is relayed or stored, and 451 when
        anything on the way failed, so Exchange keeps the message and retries. With telemetry
        on, one span per email with a child per step, and the email's metrics
        (gateway/telemetry.py, docs/observability.md); a telemetry failure never changes the answer."""
        with telemetry.email_check() as span:
            reply = await self._check_and_act(envelope)
            span.set(reply_code=int(reply[:3]))
            return reply

    async def _check_and_act(self, envelope) -> str:
        span = telemetry.current()
        msg = message_from_bytes(envelope.content, policy=policy.default)

        if self.allowed_tenant:
            # Every Microsoft 365 tenant sends from the same Exchange ranges, so
            # an IP allow-list alone lets another tenant use this gateway.
            tenant = msg.get("X-MS-Exchange-CrossTenant-Id", "")
            if tenant.strip().lower() != self.allowed_tenant.lower():
                span.set(outcome="refused_tenant")
                return "550 5.7.1 Not accepted for this organisation"

        # A copy of our header that arrives from outside is not ours. Drop it.
        del msg[AUDIT_HEADER]

        check_id = str(uuid.uuid4())
        span.set(check_id=check_id)
        try:
            with telemetry.child("check"):
                verdict = await asyncio.wait_for(asyncio.to_thread(self._check, msg, envelope.mail_from, envelope.rcpt_tos),
                                                 timeout=self.check_timeout)
        except (ModelUnavailable, asyncio.TimeoutError) as e:
            log.warning("check %s unavailable: %s", check_id, type(e).__name__)
            span.error("check_unavailable")
            return TEMPFAIL
        except Exception as e:
            log.exception("check %s failed", check_id)
            span.error("check_failed:" + type(e).__name__)
            return TEMPFAIL

        rec = {"check_id": check_id, "message_id": msg.get("Message-ID"), **verdict.record()}
        self.records.append(rec)
        tid = telemetry.trace_id()
        log.info("check %s", json.dumps({**{k: rec[k] for k in
                                            ("check_id", "message_id", "outcome", "route", "model",
                                             "latency_ms", "model_ms", "signals", "registration")},
                                         **({"trace_id": tid} if tid else {})}))
        span.set(**{k: rec[k] for k in ("outcome", "route", "model", "latency_ms", "model_ms", "signals")},
                 pack=verdict.pack, pack_version=verdict.pack_version, model_called=bool(verdict.model_called),
                 flags=len(verdict.flags or []), registration=(verdict.registration or {}).get("match"))

        # The audit record comes before any action: no record, no send, return or hold (451, Exchange retries).
        if self.audit is not None:
            try:
                unchanged = (verdict.registration or {}).get("match") == "unchanged" and not verdict.model_called
                event = checked_record(rec, verdict, self.checker.pack, self.checker.client,
                                       envelope.mail_from, envelope.rcpt_tos,
                                       event="registered_send" if unchanged and verdict.outcome == "send" else "checked")
                with telemetry.child("audit write"):
                    await asyncio.to_thread(self.audit.append, event)
            except AuditWriteError as e:
                log.warning("audit write failed for %s: %s", check_id, e)
                span.error("audit_write_failed")
                return TEMPFAIL

        held = None
        if verdict.outcome == "send":
            reply = await self._send(envelope, msg, check_id)
            if reply.startswith("250") and verdict.flags:
                held = await self._keep_flagged(envelope, msg, verdict, rec)
        elif verdict.outcome == "return":
            reply, held = await self._return(envelope, msg, verdict, rec)
        else:
            reply, held = await self._hold(envelope, msg, verdict, rec)
        if reply[:3] in ("250", "550"):
            self._emit(envelope, msg, verdict, rec, held)
        return reply

    def _emit(self, envelope, msg: EmailMessage, verdict: Verdict, rec: dict, held) -> None:
        """The email's event for a CRM (gateway/events.py), after the gateway has answered for it. An
        event never changes what happens to the email, so any failure here is logged and ignored."""
        if self.events is None:
            return
        try:
            from .officer import mine_view
            if held is not None:
                view = mine_view(held, self._pack())
            elif verdict.outcome == "send":
                view = sent_view(rec["message_id"])
            else:
                findings = returned_findings({**rec, "route": verdict.route}, self._pack())
                if verdict.outcome == "hold":
                    findings = [{k: v for k, v in f.items() if k != "fix"} for f in findings]
                view = {**sent_view(rec["message_id"]), "reasons": findings,
                        "status": "returned" if verdict.outcome == "return" else "held",
                        "returned_by": "check" if verdict.outcome == "return" else None}
            self.events.emit(self.events.build(
                "checked", view, envelope.mail_from, envelope.rcpt_tos, check_id=rec["check_id"],
                outcome=verdict.outcome, route=verdict.route, flags=verdict.flags,
                ref=(verdict.registration or {}).get("ref"), mailer_value=mailer(msg)))
        except Exception as e:   # noqa: BLE001
            log.warning("event for %s not built: %s", rec.get("check_id"), type(e).__name__)

    def _check(self, msg: EmailMessage, mail_from: str, rcpt_tos: list[str]) -> Verdict:
        """The check, with a registered draft's answers when the email matches its registration.
        The reference line is taken out first, so the check reads the email as it was registered."""
        if self.drafts is None and not hasattr(self.checker, "check_extracted"):
            return self.checker.check_message(msg)
        ex = self.checker.extract(msg)
        ref, ex = strip_ref(ex)
        if ref is None:
            return self.checker.check_extracted(ex)
        with telemetry.child("draft lookup") as sp:
            prior, note = resolve(self.drafts, ref, ex, self.checker.pack, mail_from, rcpt_tos)
            sp.set(match=note.get("match"))
        telemetry.count("gateway.drafts.matched", match=note.get("match"))
        verdict = self.checker.check_extracted(ex, prior)
        verdict.registration = {**note, **(verdict.registration or {})}
        return verdict

    async def _send(self, envelope, msg: EmailMessage, check_id: str) -> str:
        """Relay the checked email. 250 only when Exchange took it."""
        msg[AUDIT_HEADER] = f"checked; id={check_id}; route=send"
        try:
            with telemetry.child("relay", "CLIENT", transport=type(self.delivery).__name__):
                await asyncio.to_thread(self.delivery.deliver, envelope.mail_from, envelope.rcpt_tos, msg.as_bytes())
        except DeliveryError as e:
            log.warning("relay failed for %s: %s", check_id, e)
            telemetry.current().error("relay_failed")
            return TEMPFAIL
        return f"250 2.0.0 Checked and sent id={check_id}"

    async def _keep_flagged(self, envelope, msg: EmailMessage, verdict: Verdict, rec: dict):
        """A sent email with a flag (a question with `flag_if_true`, such as an offer of value) in the
        hold store, already decided (`sent`), so its queue can review it afterwards (officer API,
        GET /api/flagged). The email is sent and its audit record has the flags, so a failed write
        is logged and the email is only missing from that list."""
        if self.holds is None:
            return None
        check_id = rec["check_id"]
        record = {**rec, "review_text": verdict.review_text, "flagged_by": "check"}
        try:
            h = await asyncio.to_thread(self.holds.put, FLAGGED_QUEUE, envelope.mail_from, envelope.rcpt_tos,
                                        msg.as_bytes(), record, "sent", "gateway")
            log.info("flagged %s kept as %s for %s", check_id, h.id,
                     ",".join(sorted({f.get("queue", "") for f in verdict.flags})))
            return h
        except Exception as e:   # HoldWriteError, or a store without the sent state
            log.warning("flagged %s not kept for review: %s", check_id, type(e).__name__)
            return None

    async def _return(self, envelope, msg: EmailMessage, verdict: Verdict, rec: dict):
        """Back to the sender: a stored notice and 250, or a 550 the sender's server turns into an NDR.
        Returns (the SMTP answer, the email as kept for an appeal or None)."""
        check_id = rec["check_id"]
        if self.notices is None or not self.notices.active:
            return reject_line(verdict, check_id), None
        # Stored before 250: once Exchange hears 250 it forgets the message.
        try:
            with telemetry.child("notice write"):
                n = await asyncio.to_thread(self.notices.store.put, "returned", envelope.mail_from, envelope.rcpt_tos,
                                            envelope.content, notice_record(rec, verdict, self._pack()))
        except NoticeWriteError as e:
            log.warning("notice write failed for %s: %s", check_id, e)
            telemetry.current().error("notice_write_failed")
            return TEMPFAIL, None
        log.info("returned %s by notice %s", check_id, n.id)
        held = await self._keep_returned(envelope, msg, verdict, rec, n.id)
        return f"250 2.0.0 Not delivered; returned to the sender by notice id={check_id}", held

    async def _keep_returned(self, envelope, msg: EmailMessage, verdict: Verdict, rec: dict, notice_id: str):
        """The returned email in the hold store, already decided, so its rep can appeal it
        (officer API, POST /api/appeals). The notice is already stored and the rep gets it
        either way, so a failed write is logged and the email simply can't be appealed."""
        check_id = rec["check_id"]
        msg[AUDIT_HEADER] = f"returned; id={check_id}; route={verdict.route}"
        record = {**rec, "review_text": verdict.review_text, "returned_by": "check",
                  "decision": {"action": "return", "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                               "by": {"type": "gateway"}, "notice_id": notice_id}}
        try:
            return await asyncio.to_thread(self.holds.put, verdict.route, envelope.mail_from, envelope.rcpt_tos,
                                           msg.as_bytes(), record, "returned", "gateway")
        except Exception as e:   # HoldWriteError, or a store without the returned state
            log.warning("returned %s not kept for appeal: %s", check_id, type(e).__name__)
            return None

    async def _hold(self, envelope, msg: EmailMessage, verdict: Verdict, rec: dict):
        """Store the email for a reviewer. 250 only when it is stored. Returns (the SMTP answer, the hold)."""
        check_id = rec["check_id"]
        msg[AUDIT_HEADER] = f"held; id={check_id}; route={verdict.route}"
        # The reviewer works from the redacted text and the reasons. The original
        # is stored for release, and shown only through a logged reveal.
        review = {**rec, "review_text": verdict.review_text}
        try:
            with telemetry.child("hold write"):
                held = await asyncio.to_thread(self.holds.put, verdict.route, envelope.mail_from,
                                               envelope.rcpt_tos, msg.as_bytes(), review)
        except HoldWriteError as e:
            # Not stored means not accepted. Exchange keeps it and retries.
            log.warning("hold write failed for %s: %s", check_id, e)
            telemetry.current().error("hold_write_failed")
            return TEMPFAIL, None
        log.info("held %s in %s", held.id, verdict.route)
        if self.notices is not None and self.notices.active and self.notices.notify_on_hold:
            try:
                await asyncio.to_thread(self.notices.store.put, "held", envelope.mail_from, envelope.rcpt_tos,
                                        envelope.content, notice_record(rec, verdict, self._pack()))
            except NoticeWriteError as e:
                # The hold is stored; only the courtesy notice is lost.
                log.warning("hold notice not stored for %s: %s", check_id, e)
        return f"250 2.0.0 Held for review id={held.id}", held

    def _pack(self) -> dict | None:
        return getattr(self.checker, "pack", None)


def notice_record(rec: dict, verdict: Verdict, pack: dict | None = None) -> dict:
    """What the notice needs: the reference and up to three findings, in the
    words the reviewer reads. No text from the email, and no addresses (the
    envelope is stored separately)."""
    findings = returned_findings({**rec, "route": verdict.route}, pack)
    return {"check_id": rec["check_id"], "message_id": rec.get("message_id"), "route": verdict.route, "pack": verdict.pack,
            "pack_version": verdict.pack_version, "findings": findings}


# ---------------------------------------------------------------- certificate

def secret_to_pem(value: str, content_type: str | None) -> str:
    """A Key Vault secret as PEM: private key, then the certificate and its chain.

    A certificate imported into Key Vault is stored as base64 PKCS#12
    (application/x-pkcs12) unless it was imported as PEM. Exchange validates the
    chain, so the intermediates in the PKCS#12 file are kept, leaf first."""
    if (content_type or "").lower() != "application/x-pkcs12":
        return value
    import base64

    from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, pkcs12
    key, cert, chain = pkcs12.load_key_and_certificates(base64.b64decode(value), None)
    if key is None or cert is None:
        raise ValueError("PKCS#12 secret without a key or a certificate")
    out = key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
    out += cert.public_bytes(Encoding.PEM)
    out += b"".join(c.public_bytes(Encoding.PEM) for c in chain or [])
    return out.decode()


def _key_vault_secret(uri: str) -> tuple[str, str]:
    """(PEM, version id) of a Key Vault secret, read with the app's identity."""
    body = key_vault_secret(uri)
    return secret_to_pem(body["value"], body.get("contentType")), body["id"]


def _pem_file(pem: str) -> str:
    fd, path = tempfile.mkstemp(suffix=".pem")
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(pem)
    return path


def _cert_files() -> tuple[str | None, str | None, str | None]:
    """(cert path, key path, Key Vault version). Sources, first found wins:
    TLS_CERT_SECRET_URI (Key Vault, read with the managed identity),
    TLS_CERT_PEM (a PEM in the environment), TLS_CERT and TLS_KEY (files)."""
    uri = os.environ.get("TLS_CERT_SECRET_URI")
    if uri:
        try:
            pem, version = _key_vault_secret(uri)
            return _pem_file(pem), None, version
        except Exception as e:
            # Without a certificate there is no STARTTLS, and Exchange's
            # connector requires TLS, so mail queues in Exchange. Fail closed.
            log.warning("certificate not loaded from Key Vault: %s", type(e).__name__)
            return None, None, None
    pem = os.environ.get("TLS_CERT_PEM")
    if pem:
        return _pem_file(pem), None, None
    return os.environ.get("TLS_CERT"), os.environ.get("TLS_KEY"), None


def _watch_certificate(uri: str, version: str | None, every: float) -> None:
    """Restart when Key Vault has a new certificate version (or a first one).

    The process exits and the platform starts it again with the new
    certificate. Exchange sees a refused connection or a 451 for a few
    seconds and retries, so no mail is lost."""
    def loop():
        while True:
            time.sleep(every)
            try:
                _, current = _key_vault_secret(uri)
            except Exception:   # noqa: S112 (Key Vault not reachable: ask again next time)
                continue
            if current != version:
                log.warning("certificate version changed; restarting to load it")
                os._exit(3)
    threading.Thread(target=loop, daemon=True).start()


TLS_SOURCES = ("TLS_CERT_SECRET_URI", "TLS_CERT_PEM", "TLS_CERT")


def listener_tls(cert: str | None, key: str | None, exo_cert_mode: str = "off") -> ssl.SSLContext | None:
    """The SMTP listener's TLS context. Fails closed: with TLS_MODE=require (the default) the gateway
    does not start without a certificate it could load, so it never takes mail without STARTTLS.
    Exchange keeps the mail queued and the platform restarts the gateway. TLS_MODE=off, for local
    tests only, allows plain SMTP when no certificate is configured at all; a certificate that is
    configured but fails to load stops the gateway in either mode."""
    mode = os.environ.get("TLS_MODE", "require").strip().lower()
    if mode not in ("require", "off"):
        log.error("TLS_MODE must be require or off, not %r: refusing to start", mode)
        raise SystemExit(2)
    configured = any(os.environ.get(k) for k in TLS_SOURCES)
    if not cert:
        if configured or mode == "require" or exo_cert_mode == "require":
            log.error("no TLS certificate loaded (%s): refusing to start. TLS_MODE=off is for local tests only",
                      "configured but not loaded" if configured else "none configured")
            raise SystemExit(2)
        log.warning("TLS_MODE=off and no certificate: STARTTLS is off and mail is accepted in plain text. Local tests only")
        return None
    try:
        return _tls_context(cert, key, exo_cert_mode)
    except (ssl.SSLError, OSError, ValueError) as e:
        log.error("TLS certificate could not be loaded (%s): refusing to start", type(e).__name__)
        raise SystemExit(2) from None


def _tls_context(cert: str | None, key: str | None, exo_cert_mode: str = "off") -> ssl.SSLContext | None:
    if not cert:
        return None
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(cert, key)
    exo_cert.request_client_cert(ctx, exo_cert_mode)
    return ctx


def build_delivery(cert: str | None, key: str | None):
    if os.environ.get("DELIVERY", "mock") == "mock":
        return MockDelivery()
    transport = os.environ.get("RELAY_TRANSPORT", "smtp").lower()
    if transport == "graph":
        # Approved mail through Graph as the original sender, with the approval
        # header the transport rule excepts. The header's value is a Key Vault
        # secret, read with the managed identity and never logged.
        uri = os.environ.get("APPROVED_TOKEN_SECRET_URI")
        if not uri:
            raise SystemExit("RELAY_TRANSPORT=graph needs APPROVED_TOKEN_SECRET_URI")
        return GraphRelay(SecretToken(uri, ttl=float(os.environ.get("APPROVED_TOKEN_TTL", "300"))))
    if transport != "smtp":
        raise SystemExit(f"RELAY_TRANSPORT must be smtp or graph, not {transport!r}")
    # The same certificate goes out as the client certificate on the return
    # leg. That is what the inbound connector in Exchange checks.
    return SmtpRelay(os.environ["RELAY_HOST"], int(os.environ.get("RELAY_PORT", "25")),
                     cert=cert, key=key,
                     helo=os.environ.get("GATEWAY_HOSTNAME"),
                     # Off only for a local catch-all mailbox. Exchange requires TLS.
                     starttls=os.environ.get("RELAY_STARTTLS", "on") != "off")


def build_commit() -> str:
    """The git commit the image was built from (GIT_COMMIT, set at build time), or "unknown"."""
    return os.environ.get("GIT_COMMIT") or "unknown"


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # aiosmtpd logs every connection, including the platform's TCP probes.
    logging.getLogger("mail.log").setLevel(logging.WARNING)
    # The Azure SDKs log every HTTP request at INFO; the notice worker polls storage.
    logging.getLogger("azure").setLevel(logging.WARNING)
    telemetry.setup()  # on when APPLICATIONINSIGHTS_CONNECTION_STRING is set, unless TELEMETRY=off
    log.info("build %s", build_commit())
    cert, key, version = _cert_files()
    exo_mode = exo_cert.mode_from_env()
    tls = listener_tls(cert, key, exo_mode)   # SystemExit, before anything starts, if TLS can't be set up
    if os.environ.get("TLS_CERT_SECRET_URI"):
        _watch_certificate(os.environ["TLS_CERT_SECRET_URI"], version,
                           float(os.environ.get("CERT_CHECK_SECONDS", "300")))
    checker = Checker()
    approved_source = approved_source_from_env()
    if approved_source is not None:
        # One load before mail is accepted; if it fails, mail with approved text waits (451) until one works.
        approved_source.refresh()
        approved_source.start()
        checker.approved_source = approved_source
        telemetry.observe("gateway.approved_set.age", lambda: approved_source.info()["checked_seconds_ago"])
    delivery = build_delivery(cert, key)
    notices = service_from_env(checker.pack, delivery)
    if notices is not None:
        notices.start(float(os.environ.get("NOTICE_POLL_SECONDS", "10")))
    if not isinstance(delivery, MockDelivery) and not os.environ.get("ALLOWED_TENANT_ID"):
        log.warning("ALLOWED_TENANT_ID is not set: mail from any Microsoft 365 tenant that can connect is checked "
                    "and relayed. Set it outside local tests")
    handler = GatewayHandler(checker, delivery, store_from_env(),
                             check_timeout=float(os.environ.get("CHECK_TIMEOUT", "30")),
                             allowed_tenant=os.environ.get("ALLOWED_TENANT_ID") or None, notices=notices,
                             exo_cert_mode=exo_mode, audit=audit_from_env(), drafts=drafts_from_env(),
                             events=sink_from_env())
    if handler.events is not None:
        telemetry.observe("gateway.events.queued", lambda: len(handler.events.queue))
    ctl = Controller(handler, hostname="0.0.0.0", port=int(os.environ.get("LISTEN_PORT", "2525")),   # noqa: S104 (in a container)
                     server_hostname=os.environ.get("GATEWAY_HOSTNAME"),
                     tls_context=tls, require_starttls=tls is not None)
    ctl.start()
    log.info("listening on %s:%s, STARTTLS %s, Exchange client certificate %s, delivery %s, holds %s, model %s, pack %s, "
             "return %s, approved text %s, draft registration %s, events %s, telemetry %s", ctl.hostname,
             ctl.port, "on" if tls else "off", exo_mode if tls else "off", type(handler.delivery).__name__, type(handler.holds).__name__,
             handler.checker.client.name, handler.checker.pack.get("pack"),
             f"notice by {type(notices.sender).__name__}" if notices else "ndr",
             "from the approved set service" if approved_source is not None else "from the pack",
             type(handler.drafts).__name__ if handler.drafts is not None else "off",
             "on" if handler.events is not None else "off", "on" if telemetry.enabled() else "off")
    try:
        asyncio.get_event_loop().run_forever()
    except KeyboardInterrupt:
        pass
    finally:
        ctl.stop()


if __name__ == "__main__":
    main()
