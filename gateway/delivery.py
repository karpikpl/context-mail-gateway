"""Where checked mail goes next.

MockDelivery keeps messages in a list, for local runs and tests.
SmtpRelay sends them back to Exchange Online on port 25, presenting the
gateway's certificate, which is what the inbound connector checks
(RELAY_TRANSPORT=smtp, the default).
GraphRelay submits them through Microsoft Graph as the original sender
(RELAY_TRANSPORT=graph), for when Exchange refuses the relay's IP.
"""
from __future__ import annotations

import base64
import json
import logging
import smtplib
import ssl
import time
from typing import Protocol

log = logging.getLogger("gateway.delivery")


class DeliveryError(Exception):
    """The relay didn't take the message. `code` is the SMTP reply code when
    there is one: 5xx is a permanent refusal (for example an IP blocklist),
    4xx temporary. Either way the gateway answers 451 for the mail it holds."""

    def __init__(self, msg: str, code: int | None = None, http_status: int | None = None):
        super().__init__(msg)
        self.code = code
        self.http_status = http_status   # Graph relay: the HTTP status when it wasn't 202

    @property
    def permanent(self) -> bool:
        return self.code is not None and 500 <= self.code < 600


class Delivery(Protocol):
    """Anything that can pass an email on. Raises DeliveryError when it could not."""

    def deliver(self, mail_from: str, rcpt_tos: list[str], content: bytes) -> None: ...


class MockDelivery:
    def __init__(self) -> None:
        self.sent: list[tuple[str, list[str], bytes]] = []

    def deliver(self, mail_from: str, rcpt_tos: list[str], content: bytes) -> None:
        self.sent.append((mail_from, list(rcpt_tos), content))


class _ReplySMTP(smtplib.SMTP):
    """smtplib.SMTP that remembers the reply to DATA."""

    def data(self, msg):
        code, resp = super().data(msg)
        self.last_data_reply = (code, resp)
        return code, resp


class SmtpRelay:
    def __init__(self, host: str, port: int = 25, cert: str | None = None, key: str | None = None,
                 helo: str | None = None, timeout: float = 30.0, starttls: bool = True):
        self.host, self.port, self.helo, self.timeout = host, port, helo, timeout
        self.starttls = starttls
        self.last_reply = ""
        self.ctx = ssl.create_default_context()
        if cert:
            self.ctx.load_cert_chain(cert, key)

    def deliver(self, mail_from: str, rcpt_tos: list[str], content: bytes) -> None:
        try:
            with _ReplySMTP(self.host, self.port, local_hostname=self.helo, timeout=self.timeout) as s:
                if self.starttls:
                    s.starttls(context=self.ctx)
                    s.ehlo()
                refused = s.sendmail(mail_from, rcpt_tos, content)
                # The server's answer to the data, kept for the log (queue ID).
                self.last_reply = f"{s.last_data_reply[0]} {s.last_data_reply[1].decode(errors='replace')}" \
                    if hasattr(s, "last_data_reply") else ""
        except smtplib.SMTPRecipientsRefused as e:
            codes = [c for c, _ in e.recipients.values()]
            raise DeliveryError(str(e.recipients), code=max(codes) if codes else None) from e
        except smtplib.SMTPResponseException as e:
            raise DeliveryError(str(e), code=e.smtp_code) from e
        except (smtplib.SMTPException, OSError) as e:
            raise DeliveryError(str(e)) from e
        if refused:
            raise DeliveryError(f"refused: {sorted(refused)}", code=max(c for c, _ in refused.values()))


# ---------------------------------------------------------------- Graph relay

APPROVED_HEADER = "X-CMG-Approved"

# Headers left out of a Graph submission, by prefix or exact name (lower case).
# The message is submitted again, as a new message from the sender's mailbox,
# so Exchange stamps all of these again itself. What each group is and why it
# goes, in docs/exchange-setup.md#approved-mail-over-graph.
DROP_PREFIXES = (
    "x-ms-exchange-",      # Exchange's transport state from the first pass: organisation, auth,
                           # cross-tenant identity, SCL, routing marks. Carried into a new
                           # submission they assert state this submission doesn't have
    "x-ms-",               # other first-pass stamps: x-ms-office365-filtering-*, x-ms-has-attach,
                           # x-ms-tnef-correlator, x-ms-publictraffictype, x-ms-traffictypediagnostic
    "x-microsoft-antispam",  # spam verdicts from the first pass
    "x-forefront-antispam",
    "x-eop",               # x-eopattributedmessage, x-eoptenantattributedmessage
    "arc-",                # ARC seals over the first hop; a new submission starts a new chain
)
DROP_NAMES = frozenset({
    "received",            # trace of the first pass; the new message gets its own
    "return-path",         # set by the receiving server, never by the sender
    "received-spf",
    "authentication-results",
    "dkim-signature",      # Exchange signs the new message on the way out
    "x-originating-ip",
    "x-cmg-approved",      # any copy that came in: only the gateway sets it
    "bcc",                 # rebuilt from the envelope below
})


def _dropped(name: str) -> bool:
    n = name.strip().lower()
    return n in DROP_NAMES or n.startswith(DROP_PREFIXES)


def _split_headers(content: bytes) -> tuple[list[tuple[str, bytes]], bytes, bytes]:
    """(fields, line ending, body). Each field is (name, raw bytes including
    its folded continuation lines). The body is returned untouched."""
    nl = b"\r\n" if b"\r\n" in content[:2000] else b"\n"
    sep = nl + nl
    i = content.find(sep)
    head, body = (content, b"") if i < 0 else (content[:i + len(nl)], content[i + len(sep):])
    fields: list[tuple[str, bytes]] = []
    for line in head.split(nl):
        if not line:
            continue
        if line[:1] in (b" ", b"\t") and fields:
            name, raw = fields[-1]
            fields[-1] = (name, raw + nl + line)
            continue
        name = line.split(b":", 1)[0].decode("ascii", "replace")
        fields.append((name, line))
    return fields, nl, body


def prepare_for_graph(content: bytes, rcpt_tos: list[str], token: str) -> tuple[bytes, dict]:
    """The original message, ready for Graph sendMail as MIME.

    Keeps every header except the ones in DROP_PREFIXES and DROP_NAMES, keeps
    the body byte for byte, adds the approval header, and lists in Bcc the
    envelope recipients the To and Cc headers don't name (Graph takes the
    recipients from the headers, Exchange gave them to us in the envelope).
    Returns the bytes and what changed, without the token, for the log."""
    from email.utils import getaddresses
    fields, nl, body = _split_headers(content)
    kept = [(n, raw) for n, raw in fields if not _dropped(n)]
    dropped = sorted({n.strip().lower() for n, _ in fields if _dropped(n)})
    shown = {a.lower() for _, a in getaddresses(
        [raw.split(b":", 1)[1].decode("utf-8", "replace") for n, raw in kept
         if n.strip().lower() in ("to", "cc") and b":" in raw]) if a}
    envelope = [r for r in rcpt_tos if r]
    bcc = [r for r in envelope if r.lower() not in shown]
    header_only = len(shown - {r.lower() for r in envelope})
    extra = [f"{APPROVED_HEADER}: {token}".encode()]
    if bcc:
        extra.append(b"Bcc: " + ", ".join(bcc).encode())
    head = nl.join([raw for _, raw in kept] + extra) + nl
    info = {"dropped": dropped, "bcc_added": len(bcc), "header_only_recipients": header_only,
            "message_id": any(n.strip().lower() == "message-id" for n, _ in kept)}
    return head + nl + body, info


def _without_message_id(mime: bytes) -> bytes:
    fields, nl, body = _split_headers(mime)
    return nl.join(raw for n, raw in fields if n.strip().lower() != "message-id") + nl + nl + body


def key_vault_secret(uri: str) -> dict:
    """A Key Vault secret as the service returns it (`value`, `id`, `contentType`), read with the
    app's identity. Raises when the vault can't be reached or refuses."""
    import requests
    from azure.identity import DefaultAzureCredential
    token = DefaultAzureCredential().get_token("https://vault.azure.net/.default").token
    r = requests.get(f"{uri.rstrip('/')}?api-version=7.4", headers={"Authorization": f"Bearer {token}"}, timeout=15)
    r.raise_for_status()
    return r.json()


class SecretToken:
    """A Key Vault secret's value, read with the managed identity and kept for
    `ttl` seconds, so a rotated value is picked up without a restart. If a
    refresh fails, the last value is used; with no value at all, delivery
    fails (closed). The value is never logged."""

    def __init__(self, uri: str, ttl: float = 300.0, reader=None, clock=time.monotonic):
        self.uri, self.ttl, self._clock = uri, ttl, clock
        self._reader = reader or self._read
        self._value: str | None = None
        self._at = 0.0

    def _read(self) -> str:
        return key_vault_secret(self.uri)["value"].strip()

    def __call__(self) -> str:
        now = self._clock()
        if self._value is None or now - self._at > self.ttl:
            try:
                value = self._reader()
                if not value:
                    raise ValueError("empty secret")
                self._value, self._at = value, now
            except Exception as e:
                if self._value is None:
                    raise DeliveryError(f"approval token not available: {type(e).__name__}") from e
                log.warning("approval token not refreshed (%s); using the last value", type(e).__name__)
        return self._value


class GraphRelay:
    """Approved mail back into Exchange through Microsoft Graph, as the original
    sender: POST /users/{sender}/sendMail with the original MIME, base64,
    Content-Type text/plain, plus the X-CMG-Approved header that the transport
    rule excepts. 202 is delivered; anything else raises DeliveryError, so the
    gateway answers 451 (Exchange keeps the message) or a release leaves the
    hold pending.

    For when the relay IP has no reputation and the certificate-based inbound
    connector isn't enabled yet. The trade-offs are in docs/exchange-setup.md."""

    URL = "https://graph.microsoft.com/v1.0/users/{sender}/sendMail"

    def __init__(self, token, credential=None, post=None, timeout: float = 30.0):
        self.token, self.timeout = token, timeout
        self._credential = credential
        self._post = post or self._requests_post
        self.last_reply = ""

    def _bearer(self) -> str:
        if self._credential is None:
            from azure.identity import DefaultAzureCredential
            self._credential = DefaultAzureCredential()
        return self._credential.get_token("https://graph.microsoft.com/.default").token

    def _requests_post(self, url: str, data: bytes, headers: dict, timeout: float):
        import requests
        return requests.post(url, data=data, headers=headers, timeout=timeout)

    def _send(self, sender: str, mime: bytes):
        from urllib.parse import quote
        headers = {"Authorization": f"Bearer {self._bearer()}", "Content-Type": "text/plain"}
        return self._post(self.URL.format(sender=quote(sender, safe="@")), base64.b64encode(mime), headers,
                          self.timeout)

    def deliver(self, mail_from: str, rcpt_tos: list[str], content: bytes) -> None:
        if not mail_from or "@" not in mail_from:
            raise DeliveryError("graph relay needs the sender's address; the envelope sender is empty")
        token = self.token()
        mime, info = prepare_for_graph(content, rcpt_tos, token)
        try:
            r = self._send(mail_from, mime)
            if r.status_code == 400 and info["message_id"]:
                # Keep the original Message-ID when Graph takes it; if Graph
                # refuses the message, try once more without it.
                log.warning("graph relay: HTTP 400 with the original Message-ID, retrying without it")
                r = self._send(mail_from, _without_message_id(mime))
                info["message_id"], info["retried_without_message_id"] = False, True
        except DeliveryError:
            raise
        except Exception as e:  # network or credential
            raise DeliveryError(f"graph relay: {type(e).__name__}") from e
        rid = (getattr(r, "headers", None) or {}).get("request-id", "")
        if r.status_code == 202:
            self.last_reply = f"202 Accepted request-id={rid}"
            log.info("relay graph %s", json.dumps({"status": 202, "request_id": rid, **info}))
            return
        text = (getattr(r, "text", "") or "")[:300].replace(token, "[token]")
        raise DeliveryError(f"graph relay HTTP {r.status_code} request-id={rid}: {text}", http_status=r.status_code)
