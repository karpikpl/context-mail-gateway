"""Return by branded notice: stored before 250, sent by a worker, NDR fallback."""
import asyncio
import re
from email import message_from_bytes, policy
from types import SimpleNamespace

import pytest

from checker.check import Checker, load_pack
from checker.model import MockDecisionClient
from gateway.delivery import MockDelivery
from gateway.notices import (MemoryNoticeStore, FileNoticeStore, Notice, NoticeSendError, NoticeService,
                             NoticeWriteError, backoff, mime_message, render)
from gateway.server import GatewayHandler

REP, DOCTOR = "sam.rivera@fernhill.example", "dr.moss@clinic.example"
RETURNED = (b"From: Sam Rivera <" + REP.encode() + b">\r\nTo: Dr. Ada Moss <" + DOCTOR.encode() + b">\r\n"
            b"Cc: office@clinic.example\r\nSubject: Product A\r\n\r\n"
            b"Hi Dr. Moss, between us it's the safest option out there and clears skin faster than "
            b"the pill they use. Call me on 555-201-3344.\r\n")


class FakeSender:
    def __init__(self, ready=True, fail=0, permanent=False):
        self.mailbox = "compliance@fernhill.example"
        self.ready, self.fail, self.permanent = ready, fail, permanent
        self.sent: list[bytes] = []

    def probe(self):
        return (self.ready, "HTTP 400" if self.ready else "HTTP 403: ErrorAccessDenied")

    def send(self, mime: bytes, to: str) -> None:
        if self.fail:
            self.fail -= 1
            raise NoticeSendError("HTTP 503", permanent=self.permanent)
        self.sent.append(mime)


class BrokenStore(MemoryNoticeStore):
    def put(self, *a, **k):
        raise NoticeWriteError("storage unreachable")


def service(store=None, sender=None):
    s = NoticeService(store or MemoryNoticeStore(), sender or FakeSender(), load_pack("pharma"))
    s.check_permission()
    return s


def smtp(handler, content=RETURNED):
    env = SimpleNamespace(content=content, mail_from=REP, rcpt_tos=[DOCTOR, "office@clinic.example"])
    return asyncio.run(handler.handle_DATA(None, None, env))


def handler(notices):
    return GatewayHandler(Checker(client=MockDecisionClient()), MockDelivery(), notices=notices)


def test_return_is_stored_before_250_and_not_delivered():
    svc = service()
    h = handler(svc)
    reply = smtp(h)
    assert reply.startswith("250 ") and "returned to the sender by notice" in reply
    [n] = svc.store.items.values()
    assert n.state == "pending" and n.content == RETURNED and n.kind == "returned"
    assert h.delivery.sent == []


def test_store_failure_answers_451():
    reply = smtp(handler(service(store=BrokenStore())))
    assert reply.startswith("451 ")


def test_without_the_permission_it_falls_back_to_the_ndr():
    svc = service(sender=FakeSender(ready=False))
    reply = smtp(handler(svc))
    assert reply.startswith("550 5.7.1 Not sent:")
    assert svc.store.items == {} and "403" in svc.reason


def test_ndr_mode_needs_no_service():
    assert smtp(handler(None)).startswith("550 5.7.1 ")


def test_worker_retries_with_backoff_then_sends():
    sender = FakeSender(fail=2)
    svc = service(sender=sender)
    smtp(handler(svc))
    [n] = svc.store.items.values()
    t0 = n.created
    assert svc.run_once(t0) == 0 and n.attempts == 1 and n.next_attempt == t0 + backoff(1)
    assert svc.run_once(t0 + 1) == 0  # not due yet
    assert svc.run_once(n.next_attempt) == 0 and n.attempts == 2
    assert svc.run_once(n.next_attempt) == 1 and n.state == "sent" and len(sender.sent) == 1
    assert svc.run_once(n.next_attempt + 9999) == 0  # sent once


def test_a_lost_permission_switches_new_returns_to_the_ndr_and_keeps_the_notice():
    sender = FakeSender(fail=1, permanent=True)
    svc = service(sender=sender)
    h = handler(svc)
    smtp(h)
    svc.run_once()
    [n] = svc.store.items.values()
    assert n.state == "pending" and not svc.active
    assert smtp(h).startswith("550 5.7.1 ")


def test_notices_survive_a_restart(tmp_path):
    svc = service(store=FileNoticeStore(tmp_path))
    smtp(handler(svc))
    again = service(store=FileNoticeStore(tmp_path))
    assert again.run_once() == 1
    assert FileNoticeStore(tmp_path).due(0) == []


def test_lease_stops_a_second_worker():
    store = MemoryNoticeStore()
    n = store.put("returned", REP, [DOCTOR], b"x", {"check_id": "c" * 36, "findings": []})
    assert store.lease(n, 100.0) and not store.lease(n, 101.0)


def sent_raw():
    sender = FakeSender()
    svc = service(sender=sender)
    smtp(handler(svc))
    svc.run_once()
    return sender.sent[0]


def sent_notice():
    return message_from_bytes(sent_raw(), policy=policy.default)


def test_notice_has_text_html_and_the_original_intact():
    m = sent_notice()
    assert m["Subject"] == "Your email was not sent" and m["To"] == REP
    text = m.get_body(("plain",)).get_content()
    page = m.get_body(("html",)).get_content()
    for part in (text, page):
        assert "Flagged" in part and "Why" in part and "Fix" in part
        assert "Your original email is attached" in part and "Reference:" in part
    [att] = list(m.iter_attachments())
    assert att.get_content_type() == "message/rfc822" and att.get_filename() == "Original email.eml"
    assert att.get("Content-Transfer-Encoding", "7bit") in ("7bit", "8bit")
    raw = sent_raw()
    original = RETURNED.replace(b"\r\n", b"\n").strip()
    assert original in raw.replace(b"\r\n", b"\n")


def test_notice_carries_no_addresses_beyond_sender_and_recipients_and_no_email_text():
    m = sent_notice()
    for part in (m.get_body(("plain",)).get_content(), m.get_body(("html",)).get_content(), m["Subject"]):
        addresses = set(re.findall(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", part))
        assert addresses <= {REP, DOCTOR, "office@clinic.example"}
        assert "555-201-3344" not in part and "safest option" not in part
    assert "Product A" not in m["Subject"]


def test_template_links_fill_the_reference():
    n = Notice("id", "returned", REP, [DOCTOR], b"x", {"check_id": "abcdef12" + "0" * 28, "findings": [
        {"flagged": "A claim", "why": "Because", "fix": "Reword"}]})
    _, page, text = render(n, load_pack("pharma"))
    assert "ref=abcdef12" in page and "Reference: abcdef12" in text and "Fernhill Pharma" in page


def test_a_returned_notice_links_to_a_review_of_that_email_when_the_pack_says_where():
    pack = load_pack("pharma")
    pack = {**pack, "notice": {**(pack.get("notice") or {}), "review_url": "https://crm.example/sent?message_id={message_id}"}}
    rec = {"check_id": "abcdef12" + "0" * 28, "message_id": "<a1@fernhill.example>", "findings": []}
    _, page, text = render(Notice("id", "returned", REP, [DOCTOR], b"x", rec), pack)
    assert "https://crm.example/sent?message_id=%3Ca1%40fernhill.example%3E" in text and "Ask for a review" in page
    _, _, held = render(Notice("id", "held", REP, [DOCTOR], b"x", rec), pack)
    _, _, confirmed = render(Notice("id", "returned", REP, [DOCTOR], b"x",
                                    {**rec, "appeal_confirmed": True, "reviewer_note": "It stays returned."}), pack)
    _, _, plain = render(Notice("id", "returned", REP, [DOCTOR], b"x", rec), load_pack("pharma"))
    assert "Ask for a review" not in held + confirmed + plain


def test_large_original_is_not_attached_and_the_notice_says_so():
    n = Notice("id", "returned", REP, [DOCTOR], b"x" * (4 * 1024 * 1024), {"check_id": "r" * 36, "findings": []})
    m = message_from_bytes(mime_message(n, load_pack("pharma"), "compliance@fernhill.example"), policy=policy.default)
    assert list(m.iter_attachments()) == [] and "too large to attach" in m.get_body(("plain",)).get_content()


def test_hold_notice_is_off_by_default():
    svc = service()
    h = handler(svc)
    body = b"From: " + REP.encode() + b"\r\nSubject: Friday\r\n\r\nShall I bring lunch for the team on Friday?\r\n"
    assert smtp(h, body).startswith("250 2.0.0 Held")
    assert svc.store.items == {}
    svc.pack = {**svc.pack, "notice": {**svc.pack["notice"], "notify_on_hold": True}}
    assert smtp(h, body).startswith("250 2.0.0 Held")
    [n] = svc.store.items.values()
    assert n.kind == "held"
    _, _, text = render(n, svc.pack)
    assert "No action is needed" in text and "attached" not in text


def test_smtp_transport_sends_through_the_relay_from_notice_from_to_the_rep():
    from gateway.notices import SmtpSender
    relay = MockDelivery()
    svc = service(sender=SmtpSender(relay, "compliance@fernhill.example"))
    h = GatewayHandler(Checker(client=MockDecisionClient()), relay, notices=svc)
    assert smtp(h).startswith("250 ")
    assert relay.sent == []  # the original is not delivered
    assert svc.run_once() == 1
    [(mail_from, rcpts, mime)] = relay.sent
    assert mail_from == "compliance@fernhill.example" and rcpts == [REP]
    m = message_from_bytes(mime, policy=policy.default)
    assert m["From"] == "compliance@fernhill.example" and m["Subject"] == "Your email was not sent"


def test_smtp_relay_failure_is_retried():
    from gateway.delivery import DeliveryError
    from gateway.notices import SmtpSender

    class Down(MockDelivery):
        def deliver(self, *a):
            raise DeliveryError("451 try later")
    svc = service(sender=SmtpSender(Down(), "compliance@fernhill.example"))
    smtp(handler(svc))
    assert svc.run_once() == 0
    [n] = svc.store.items.values()
    assert n.state == "pending" and n.attempts == 1 and "451" in n.last_error and svc.active


class Refusing(MockDelivery):
    def __init__(self, code):
        super().__init__()
        self.code = code

    def deliver(self, *a):
        from gateway.delivery import DeliveryError
        raise DeliveryError(f"{self.code} 5.7.1 blocked", code=self.code)


def test_a_5xx_from_the_relay_marks_the_notice_blocked_and_keeps_retrying(caplog):
    from gateway.notices import SmtpSender
    svc = service(sender=SmtpSender(Refusing(550), "compliance@fernhill.example"))
    smtp(handler(svc))
    with caplog.at_level("WARNING"):
        assert svc.run_once() == 0
    [n] = svc.store.items.values()
    assert n.state == "pending" and n.next_attempt > 0 and n.last_error.startswith("blocked 550")
    assert "blocked by the relay with 550" in caplog.text and svc.active


def test_a_4xx_from_the_relay_is_a_temporary_failure(caplog):
    from gateway.notices import SmtpSender
    svc = service(sender=SmtpSender(Refusing(451), "compliance@fernhill.example"))
    smtp(handler(svc))
    with caplog.at_level("WARNING"):
        svc.run_once()
    [n] = svc.store.items.values()
    assert n.state == "pending" and not n.last_error.startswith("blocked") and "not sent" in caplog.text


@pytest.mark.parametrize("code", [550, 451])
def test_approved_mail_refused_by_the_relay_gets_451_either_way(code):
    h = GatewayHandler(Checker(client=MockDecisionClient()), Refusing(code))
    body = b"From: " + REP.encode() + b"\r\nSubject: Thursday\r\n\r\nThursday at 3 still works for me.\r\n"
    assert smtp(h, body).startswith("451 ")


def test_smtp_relay_keeps_the_reply_code():
    import smtplib

    from gateway.delivery import DeliveryError, SmtpRelay

    class FakeSMTP:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def sendmail(self, *a):
            raise smtplib.SMTPRecipientsRefused({"rep@x.example": (550, b"5.7.1 blocked using Spamhaus")})

    import gateway.delivery as d
    real = d._ReplySMTP
    d._ReplySMTP = FakeSMTP
    try:
        with pytest.raises(DeliveryError) as e:
            SmtpRelay("mx.example", starttls=False).deliver("a@x.example", ["rep@x.example"], b"x")
    finally:
        d._ReplySMTP = real
    assert e.value.code == 550 and e.value.permanent


def test_an_automatic_return_says_no_reviewer_was_involved_and_a_reviewer_return_does_not():
    from gateway.notices import Notice, render
    pack = {"notice": {"footer": "Compliance, Example Co.", "footer_automatic": "Sent by the automatic check, not by a reviewer."}}
    auto = Notice("n1", "returned", "rep@example.com", ["dr@example.org"], b"Subject: x\r\n\r\nhi\r\n", {"check_id": "c1", "findings": []})
    by_reviewer = Notice("n2", "returned", "rep@example.com", ["dr@example.org"], b"Subject: x\r\n\r\nhi\r\n",
                         {"check_id": "c2", "findings": [], "reviewer_note": "Please remove the dinner"})
    assert "not by a reviewer" in render(auto, pack)[2] and "Compliance, Example Co." not in render(auto, pack)[2]
    assert "Compliance, Example Co." in render(by_reviewer, pack)[2] and "not by a reviewer" not in render(by_reviewer, pack)[2]
