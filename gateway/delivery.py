"""Where checked mail goes next.

MockDelivery keeps messages in a list, for local runs and tests.
SmtpRelay sends them back to Exchange Online on port 25, presenting the
gateway's certificate, which is what the inbound connector checks.
"""
from __future__ import annotations

import smtplib
import ssl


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
