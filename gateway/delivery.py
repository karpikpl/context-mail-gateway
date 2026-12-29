"""Where checked mail goes next.

MockDelivery keeps messages in a list, for local runs and tests.
SmtpRelay sends them back to Exchange Online on port 25, presenting the
gateway's certificate, which is what the inbound connector checks.
"""
from __future__ import annotations

import smtplib
import ssl


class DeliveryError(Exception):
    pass


class MockDelivery:
    def __init__(self) -> None:
        self.sent: list[tuple[str, list[str], bytes]] = []

    def deliver(self, mail_from: str, rcpt_tos: list[str], content: bytes) -> None:
        self.sent.append((mail_from, list(rcpt_tos), content))


class SmtpRelay:
    def __init__(self, host: str, port: int = 25, cert: str | None = None, key: str | None = None,
                 helo: str | None = None, timeout: float = 30.0, starttls: bool = True):
        self.host, self.port, self.helo, self.timeout = host, port, helo, timeout
        self.starttls = starttls
        self.ctx = ssl.create_default_context()
        if cert:
            self.ctx.load_cert_chain(cert, key)

    def deliver(self, mail_from: str, rcpt_tos: list[str], content: bytes) -> None:
        try:
            with smtplib.SMTP(self.host, self.port, local_hostname=self.helo, timeout=self.timeout) as s:
                if self.starttls:
                    s.starttls(context=self.ctx)
                    s.ehlo()
                refused = s.sendmail(mail_from, rcpt_tos, content)
        except (smtplib.SMTPException, OSError) as e:
            raise DeliveryError(str(e)) from e
        if refused:
            raise DeliveryError(f"refused: {sorted(refused)}")
