import smtplib
import socket
import time
from email.message import EmailMessage

import pytest
from aiosmtpd.controller import Controller

from checker.check import Checker
from checker.model import FailingClient, MockDecisionClient
from gateway.delivery import DeliveryError, MockDelivery
from gateway.loopguard import AUDIT_HEADER
from gateway.server import GatewayHandler


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class SlowClient(MockDecisionClient):
    name = "slow"

    def ask(self, state, pack):
        time.sleep(2)
        return super().ask(state, pack)


class BrokenRelay(MockDelivery):
    def deliver(self, *a):
        raise DeliveryError("relay down (test)")


@pytest.fixture
def gateway():
    started = []

    def start(client=None, delivery=None, timeout=5.0):
        h = GatewayHandler(Checker(client=client or MockDecisionClient()), delivery or MockDelivery(),
                           check_timeout=timeout)
        c = Controller(h, hostname="127.0.0.1", port=free_port())
        c.start()
        started.append(c)
        return h, c.port

    yield start
    for c in started:
        c.stop()


def send(port, body, subject="Hello", extra=None):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = "rep@example.com", "doctor@example.org", subject
    m["Message-ID"] = "<test@example.com>"
    for k, v in (extra or {}).items():
        m[k] = v
    m.set_content(body)
    with smtplib.SMTP("127.0.0.1", port) as s:
        return s.sendmail("rep@example.com", ["doctor@example.org"], m.as_bytes())


def test_clean_mail_is_sent_with_audit_header(gateway):
    h, port = gateway()
    send(port, "Thursday at 3 works for me. See you then.")
    assert len(h.delivery.sent) == 1
    assert f"{AUDIT_HEADER}: checked;" in h.delivery.sent[0][2].decode()


def test_edited_claim_is_returned_with_reason(gateway):
    h, port = gateway()
    with pytest.raises(smtplib.SMTPDataError) as e:
        send(port, "Product A is approved for most adults with plaque psoriasis who are candidates for systemic therapy.")
    assert e.value.smtp_code == 550
    assert b"Flagged: Approved text PA-IND-01 was changed" in e.value.smtp_error
    assert b"Fix: Paste PA-IND-01" in e.value.smtp_error
    assert h.delivery.sent == []


def test_risky_mail_is_held_not_sent(gateway):
    h, port = gateway()
    send(port, "A few of my doctors have seen good results with Product A in their teenage patients.")
    assert h.delivery.sent == []
    [held] = h.holds.pending()
    assert held.queue == "hold_compliance"


def test_officer_release_and_reject(gateway):
    h, port = gateway()
    send(port, "Happy to cover dinner for your team after the talk.")
    send(port, "A few of my doctors have seen good results in their teenage patients.")
    a, b = h.holds.pending()
    h.holds.release(a.id, "officer-1", h.delivery)
    h.holds.reject(b.id, "officer-1")
    assert len(h.delivery.sent) == 1
    assert h.holds.pending() == []
    with pytest.raises(ValueError):
        h.holds.release(b.id, "officer-2", h.delivery)


def test_model_down_is_a_temporary_failure(gateway):
    h, port = gateway(client=FailingClient())
    with pytest.raises(smtplib.SMTPDataError) as e:
        send(port, "Thursday at 3 works for me.")
    assert e.value.smtp_code == 451
    assert h.delivery.sent == [] and h.holds.pending() == []


def test_slow_model_is_a_temporary_failure(gateway):
    h, port = gateway(client=SlowClient(), timeout=0.5)
    with pytest.raises(smtplib.SMTPDataError) as e:
        send(port, "Thursday at 3 works for me.")
    assert e.value.smtp_code == 451
    assert h.delivery.sent == []


def test_relay_down_is_a_temporary_failure(gateway):
    h, port = gateway(delivery=BrokenRelay())
    with pytest.raises(smtplib.SMTPDataError) as e:
        send(port, "Thursday at 3 works for me.")
    assert e.value.smtp_code == 451


def test_patient_identifier_is_held_even_when_model_is_down(gateway):
    # Stage 0 decides before the model, so a clear case never waits on it.
    h, port = gateway(client=FailingClient())
    send(port, "Re: the patient we discussed, DOB 03/14/1961, could you send me her chart notes?")
    [held] = h.holds.pending()
    assert held.queue == "hold_compliance"


def test_spoofed_audit_header_is_dropped(gateway):
    h, port = gateway()
    send(port, "Thursday at 3 works for me.", extra={AUDIT_HEADER: "checked; id=fake"})
    out = h.delivery.sent[0][2].decode()
    assert "id=fake" not in out
    assert out.count(f"{AUDIT_HEADER}:") == 1
