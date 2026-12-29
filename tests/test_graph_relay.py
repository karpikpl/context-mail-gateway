"""Approved mail through Graph (RELAY_TRANSPORT=graph), against a fake Graph."""
import base64
import logging
import smtplib
from email import message_from_bytes, policy
from email.message import EmailMessage
from types import SimpleNamespace

import pytest
from aiosmtpd.controller import Controller

from checker.check import Checker
from checker.model import MockDecisionClient
from gateway import admin
from gateway.delivery import APPROVED_HEADER, DeliveryError, GraphRelay, SecretToken, prepare_for_graph
from gateway.holds import MemoryHoldStore
from gateway.server import GatewayHandler, build_delivery

TOKEN = "t0ken-6f1c2a9e-not-a-real-value"
REP, DOCTOR, OFFICE = "sam.rivera@fernhill.example", "dr.moss@clinic.example", "office@clinic.example"

ORIGINAL = (
    b"Received: from BN0PR01MB0001.prod.exchangelabs.com (2603:10b6::1) by BN0PR01MB0002 with HTTPS\r\n"
    b"Received: from outlook.example by BN0PR01MB0001; Mon, 28 Dec 2026 10:00:00 +0000\r\n"
    b"ARC-Seal: i=1; a=rsa-sha256; s=arcselector; d=microsoft.com; cv=none; b=abc\r\n"
    b"DKIM-Signature: v=1; a=rsa-sha256; d=fernhill.example; s=selector1; b=xyz\r\n"
    b"Authentication-Results: dkim=none (message not signed)\r\n"
    b"From: Sam Rivera <" + REP.encode() + b">\r\n"
    b"To: Dr. Ada Moss <" + DOCTOR.encode() + b">\r\n"
    b"Cc: " + OFFICE.encode() + b"\r\n"
    b"Subject: Scheduling\r\n"
    b"Thread-Topic: Scheduling\r\n"
    b"Date: Mon, 28 Dec 2026 10:00:00 +0000\r\n"
    b"Message-ID: <BN0PR01MB0001.abc@BN0PR01MB0001.prod.exchangelabs.com>\r\n"
    b"Accept-Language: en-US\r\n"
    b"X-MS-Has-Attach:\r\n"
    b"X-MS-Exchange-Organization-SCL: -1\r\n"
    b"X-MS-Exchange-CrossTenant-Id: 00000000-0000-0000-0000-000000000001\r\n"
    b"X-MS-Exchange-CrossTenant-AuthAs: Internal\r\n"
    b"X-MS-Office365-Filtering-Correlation-Id: 1111\r\n"
    b"X-Microsoft-Antispam: BCL:0;\r\n"
    b"X-Forefront-Antispam-Report: CIP:255.255.255.255;CTRY:;LANG:en;\r\n"
    b"X-EOPAttributedMessage: 0\r\n"
    b"X-CMG-Approved: guessed-by-a-rep\r\n"
    b"X-Gateway-Check: checked; id=c1; route=send\r\n"
    b"Content-Type: text/plain; charset=\"us-ascii\"\r\n"
    b"Content-Transfer-Encoding: quoted-printable\r\n"
    b"MIME-Version: 1.0\r\n"
    b"\r\n"
    b"Hi Dr. Moss, does Tuesday at 3 work for a short visit?=20\r\n"
    b"Sam\r\n"
)


class FakeGraph:
    """Records each sendMail call and answers with the next status in `answers`."""

    def __init__(self, *answers, body=""):
        self.answers = list(answers) or [202]
        self.calls: list[dict] = []
        self.body = body

    def post(self, url, data, headers, timeout):
        self.calls.append({"url": url, "mime": base64.b64decode(data), "headers": headers})
        status = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        return SimpleNamespace(status_code=status, text=self.body, headers={"request-id": "rid-1"})


class FakeCredential:
    def get_token(self, scope):
        assert scope == "https://graph.microsoft.com/.default"
        return SimpleNamespace(token="graph-access-token")


def relay(graph, token=lambda: TOKEN):
    return GraphRelay(token, credential=FakeCredential(), post=graph.post)


def headers_of(mime: bytes):
    return message_from_bytes(mime, policy=policy.default)


def test_202_submits_the_original_as_the_sender_with_the_approval_header():
    g = FakeGraph(202)
    r = relay(g)
    r.deliver(REP, [DOCTOR, OFFICE], ORIGINAL)
    [call] = g.calls
    assert call["url"] == f"https://graph.microsoft.com/v1.0/users/{REP}/sendMail"
    assert call["headers"]["Content-Type"] == "text/plain"
    assert call["headers"]["Authorization"] == "Bearer graph-access-token"
    m = headers_of(call["mime"])
    assert m.get_all(APPROVED_HEADER) == [TOKEN]
    assert r.last_reply.startswith("202 ")


def test_body_and_allowed_headers_are_kept_byte_for_byte():
    mime, info = prepare_for_graph(ORIGINAL, [DOCTOR, OFFICE], TOKEN)
    assert mime.endswith(ORIGINAL.split(b"\r\n\r\n", 1)[1])
    for keep in (b"From: Sam Rivera", b"To: Dr. Ada Moss", b"Cc: " + OFFICE.encode(), b"Subject: Scheduling",
                 b"Thread-Topic: Scheduling", b"Date: Mon, 28 Dec 2026", b"Message-ID: <BN0PR01MB0001.abc@",
                 b"Accept-Language: en-US", b"X-Gateway-Check: checked", b"Content-Transfer-Encoding: quoted",
                 b"MIME-Version: 1.0"):
        assert keep in mime, keep
    assert info["message_id"] is True and info["bcc_added"] == 0


def test_exchange_first_pass_headers_and_any_incoming_approval_header_are_dropped():
    mime, info = prepare_for_graph(ORIGINAL, [DOCTOR, OFFICE], TOKEN)
    head = mime.split(b"\r\n\r\n", 1)[0].lower()
    for gone in (b"received:", b"arc-seal:", b"dkim-signature:", b"authentication-results:", b"x-ms-has-attach:",
                 b"x-ms-exchange-organization-scl:", b"x-ms-exchange-crosstenant-id:", b"x-microsoft-antispam:",
                 b"x-forefront-antispam-report:", b"x-eopattributedmessage:", b"guessed-by-a-rep"):
        assert gone not in head, gone
    assert "received" in info["dropped"] and "x-ms-exchange-crosstenant-id" in info["dropped"]
    assert head.count(APPROVED_HEADER.lower().encode() + b":") == 1


def test_folded_headers_stay_whole():
    folded = ORIGINAL.replace(b"Subject: Scheduling\r\n", b"Subject: Scheduling\r\n\tfor next week\r\n") \
                     .replace(b"X-MS-Exchange-Organization-SCL: -1\r\n",
                              b"X-MS-Exchange-Organization-SCL: -1\r\n\tcontinued\r\n")
    mime, _ = prepare_for_graph(folded, [DOCTOR, OFFICE], TOKEN)
    assert b"Subject: Scheduling\r\n\tfor next week\r\n" in mime
    assert b"continued" not in mime


def test_envelope_recipients_missing_from_to_and_cc_go_in_bcc():
    mime, info = prepare_for_graph(ORIGINAL, [DOCTOR, "hidden@clinic.example"], TOKEN)
    assert headers_of(mime)["Bcc"] == "hidden@clinic.example"
    # Cc names the office, which Exchange didn't hand us: counted, not removed.
    assert info["bcc_added"] == 1 and info["header_only_recipients"] == 1
    assert b"Cc: " + OFFICE.encode() in mime


def test_an_incoming_bcc_header_is_replaced_by_the_envelope():
    original = ORIGINAL.replace(b"Subject:", b"Bcc: someone.else@clinic.example\r\nSubject:")
    mime, _ = prepare_for_graph(original, [DOCTOR, OFFICE], TOKEN)
    assert b"someone.else" not in mime


@pytest.mark.parametrize("status", [400, 401, 403, 404, 413, 429, 500, 503])
def test_any_other_status_is_a_delivery_error(status):
    g = FakeGraph(status, body='{"error":{"code":"x"}}')
    with pytest.raises(DeliveryError) as e:
        relay(g).deliver(REP, [DOCTOR], ORIGINAL.replace(b"Message-ID: <BN0PR01MB0001.abc@BN0PR01MB0001.prod.exchangelabs.com>\r\n", b""))
    assert e.value.http_status == status and str(status) in str(e.value)
    assert len(g.calls) == 1


def test_400_with_a_message_id_is_tried_once_more_without_it():
    g = FakeGraph(400, 202)
    relay(g).deliver(REP, [DOCTOR, OFFICE], ORIGINAL)
    assert len(g.calls) == 2
    assert b"Message-ID:" in g.calls[0]["mime"] and b"Message-ID:" not in g.calls[1]["mime"]
    assert headers_of(g.calls[1]["mime"]).get_all(APPROVED_HEADER) == [TOKEN]


def test_a_network_error_is_a_delivery_error():
    def boom(*a):
        raise ConnectionError("unreachable")
    with pytest.raises(DeliveryError):
        GraphRelay(lambda: TOKEN, credential=FakeCredential(), post=boom).deliver(REP, [DOCTOR], ORIGINAL)


def test_no_sender_no_submission():
    g = FakeGraph(202)
    with pytest.raises(DeliveryError):
        relay(g).deliver("", [DOCTOR], ORIGINAL)
    assert g.calls == []


def test_the_token_is_never_logged_or_echoed(caplog):
    caplog.set_level(logging.DEBUG)
    g = FakeGraph(400, body=f"bad header {APPROVED_HEADER}: {TOKEN}")
    with pytest.raises(DeliveryError) as e:
        relay(g).deliver(REP, [DOCTOR], ORIGINAL)
    assert TOKEN not in str(e.value)
    relay(FakeGraph(202)).deliver(REP, [DOCTOR], ORIGINAL)
    assert TOKEN not in caplog.text and "relay graph" in caplog.text


def test_secret_token_caches_refreshes_and_fails_closed():
    now = [0.0]
    values = ["one", "two"]
    reads = []

    def reader():
        reads.append(1)
        if not values:
            raise RuntimeError("vault down")
        return values.pop(0)

    t = SecretToken("https://vault.example/secrets/cmg-approved-token", ttl=300, reader=reader, clock=lambda: now[0])
    assert t() == "one" and t() == "one" and len(reads) == 1
    now[0] = 301
    assert t() == "two"                       # rotated value picked up
    now[0] = 700
    assert t() == "two"                       # vault down: last value kept
    with pytest.raises(DeliveryError):
        SecretToken("u", reader=lambda: (_ for _ in ()).throw(RuntimeError("no access")))()


def test_build_delivery_picks_graph(monkeypatch):
    monkeypatch.setenv("DELIVERY", "smtp")
    monkeypatch.setenv("RELAY_TRANSPORT", "graph")
    monkeypatch.setenv("APPROVED_TOKEN_SECRET_URI", "https://vault.example/secrets/cmg-approved-token")
    assert isinstance(build_delivery(None, None), GraphRelay)
    monkeypatch.delenv("APPROVED_TOKEN_SECRET_URI")
    with pytest.raises(SystemExit):
        build_delivery(None, None)
    monkeypatch.setenv("RELAY_TRANSPORT", "carrier-pigeon")
    with pytest.raises(SystemExit):
        build_delivery(None, None)


# ------------------------------------------------- through the gateway and a hold

def free_port():
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def smtp_send(graph):
    h = GatewayHandler(Checker(client=MockDecisionClient()), relay(graph))
    c = Controller(h, hostname="127.0.0.1", port=free_port())
    c.start()
    try:
        m = EmailMessage()
        m["From"], m["To"], m["Subject"] = REP, DOCTOR, "Scheduling"
        m["Message-ID"] = "<sched-1@fernhill.example>"
        m.set_content("Hi Dr. Moss, does Tuesday at 3 work for a short visit? Sam")
        with smtplib.SMTP("127.0.0.1", c.port) as s:
            s.sendmail(REP, [DOCTOR], m.as_bytes())
        return None
    except smtplib.SMTPDataError as e:
        return e.smtp_code
    finally:
        c.stop()


def test_gateway_answers_250_when_graph_accepts():
    g = FakeGraph(202)
    assert smtp_send(g) is None
    [call] = g.calls
    assert headers_of(call["mime"]).get_all(APPROVED_HEADER) == [TOKEN]


@pytest.mark.parametrize("status", [403, 429, 503])
def test_gateway_answers_451_when_graph_refuses(status):
    # Fail closed: Exchange keeps the message queued and retries.
    assert smtp_send(FakeGraph(status)) == 451


def test_release_uses_the_same_path_and_a_refusal_leaves_the_hold_pending():
    store = MemoryHoldStore()
    h = store.put("officer", REP, [DOCTOR], ORIGINAL, {"reasons": []})
    with pytest.raises(DeliveryError):
        store.release(h.id, "officer-1", relay(FakeGraph(503)))
    assert store.get(h.id).decision is None and [p.id for p in store.pending()] == [h.id]
    g = FakeGraph(202)
    store.release(h.id, "officer-1", relay(g))
    assert store.get(h.id).decision == "released" and len(g.calls) == 1


def test_admin_release_refuses_without_delivery(monkeypatch, capsys):
    monkeypatch.delenv("DELIVERY", raising=False)
    assert admin.main(["release", "some-id", "officer-1"]) == 2
    assert "DELIVERY" in capsys.readouterr().err
