"""Nothing goes out unchecked: every failure in the check answers 451, sends
nothing and holds nothing, so Exchange keeps the message and retries. And the
gateway refuses mail that is not from its own tenant."""
import asyncio
import smtplib
import socket
from email.message import EmailMessage

import pytest
from aiosmtpd.controller import Controller

from checker.check import Checker
from checker.model import MockDecisionClient, ParseFailure
from gateway.delivery import MockDelivery
from gateway.server import TEMPFAIL, GatewayHandler

TENANT = "11111111-2222-3333-4444-555555555555"
OTHER_TENANT = "99999999-2222-3333-4444-555555555555"
CLEAN = "Thursday at 3 works for me. See you then."


class CrashingClient(MockDecisionClient):
    """A bug in the model client, not a declared outage."""
    name = "crashing"

    def ask(self, state, pack):
        raise RuntimeError("unexpected (test) with internal detail")


class GarbledClient(MockDecisionClient):
    """Answers, but not in a shape the code can use."""
    name = "garbled"

    def ask(self, state, pack):
        raise ParseFailure("not JSON (test)")


class HalfAnswerClient(MockDecisionClient):
    """Leaves out a question. A missing answer must never count as a no."""
    name = "half"

    def ask(self, state, pack):
        answers = super().ask(state, pack)
        answers.pop(pack["questions"][-1]["id"])
        return answers


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def gateway():
    started = []

    def start(client=None, **kw):
        h = GatewayHandler(Checker(client=client or MockDecisionClient()), MockDelivery(), check_timeout=5.0, **kw)
        c = Controller(h, hostname="127.0.0.1", port=free_port())
        c.start()
        started.append(c)
        return h, c.port

    yield start
    for c in started:
        c.stop()


def send(port, body=CLEAN, headers=None):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = "rep@example.com", "doctor@example.org", "Hello"
    for k, v in (headers or {}).items():
        m[k] = v
    m.set_content(body)
    with smtplib.SMTP("127.0.0.1", port) as s:
        return s.sendmail("rep@example.com", ["doctor@example.org"], m.as_bytes())


@pytest.mark.parametrize("client", [CrashingClient, GarbledClient, HalfAnswerClient])
def test_any_failure_in_the_check_is_451_and_nothing_is_sent_or_held(gateway, client):
    h, port = gateway(client=client())
    with pytest.raises(smtplib.SMTPDataError) as e:
        send(port)
    assert e.value.smtp_code == 451
    assert h.delivery.sent == [] and h.holds.pending() == [] and list(h.records) == []


def test_the_451_says_nothing_about_the_failure(gateway):
    h, port = gateway(client=CrashingClient())
    with pytest.raises(smtplib.SMTPDataError) as e:
        send(port)
    assert b"internal detail" not in e.value.smtp_error and b"RuntimeError" not in e.value.smtp_error


def test_an_error_outside_the_check_is_temporary_and_gives_no_detail():
    h = GatewayHandler(Checker(client=MockDecisionClient()), MockDelivery())
    reply = asyncio.run(h.handle_exception(RuntimeError("internal detail")))
    assert reply == TEMPFAIL and reply.startswith("451 ") and "internal detail" not in reply


def test_mail_from_another_tenant_is_refused_before_the_check(gateway):
    spy_calls = []

    class Spy(MockDecisionClient):
        def ask(self, state, pack):
            spy_calls.append(state)
            return super().ask(state, pack)

    h, port = gateway(client=Spy(), allowed_tenant=TENANT)
    for headers in ({}, {"X-MS-Exchange-CrossTenant-Id": OTHER_TENANT}):
        with pytest.raises(smtplib.SMTPDataError) as e:
            send(port, headers=headers)
        assert e.value.smtp_code == 550
    assert h.delivery.sent == [] and h.holds.pending() == [] and spy_calls == []


def test_mail_from_the_allowed_tenant_is_checked_and_sent(gateway):
    h, port = gateway(allowed_tenant=TENANT)
    send(port, headers={"X-MS-Exchange-CrossTenant-Id": TENANT.upper()})
    assert len(h.delivery.sent) == 1
