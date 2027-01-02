"""Where checked mail goes next.

MockDelivery keeps messages in a list, for local runs and tests.
SmtpRelay sends them back to Exchange Online on port 25, presenting the
gateway's certificate, which is what the inbound connector checks.
"""
from __future__ import annotations

import logging
import smtplib
import ssl
from typing import Protocol

log = logging.getLogger("gateway.delivery")


class DeliveryError(Exception):
    """The relay didn't take the message. `code` is the SMTP reply code when
    there is one: 5xx is a permanent refusal (for example an IP blocklist),
    4xx temporary. Either way the gateway answers 451 for the mail it holds."""

    def __init__(self, msg: str, code: int | None = None):
        super().__init__(msg)
        self.code = code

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


# ---------------------------------------------------------------- helpers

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


def key_vault_secret(uri: str) -> dict:
    """A Key Vault secret as the service returns it (`value`, `id`, `contentType`), read with the
    app's identity. Raises when the vault can't be reached or refuses."""
    import requests
    from azure.identity import DefaultAzureCredential
    token = DefaultAzureCredential().get_token("https://vault.azure.net/.default").token
    r = requests.get(f"{uri.rstrip('/')}?api-version=7.4", headers={"Authorization": f"Bearer {token}"}, timeout=15)
    r.raise_for_status()
    return r.json()
