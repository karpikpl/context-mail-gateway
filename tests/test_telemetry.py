"""Telemetry (gateway/telemetry.py): on with a connection string, off with TELEMETRY=off. One trace per
email with a span per step, officer API requests as spans, W3C context to the model and the CRM,
metrics by name, and log lines with their trace. Checked on what the exporters receive, so nothing
written in the email, and no address, can leave the process."""
import asyncio
import base64
import hashlib
import json
import logging
import re
import smtplib
import threading
import urllib.request
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace

import pytest
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult

from checker import model
from checker.check import PACKS, Checker, load_pack
from checker.model import FailingClient, FoundryDecisionClient
from gateway import telemetry
from gateway.audit import MemoryAudit
from gateway.delivery import MockDelivery
from gateway.events import EventSink, KeyVaultFingerprint, StorageQueue
from gateway.holds import MemoryHoldStore
from gateway.notices import MemoryNoticeStore, NoticeService, SmtpSender
from gateway.officer import NoAuth, OfficerApi, make_handler, pending_by_queue, route_of
from gateway.server import GatewayHandler
from tests.test_gateway import BrokenRelay, gateway, send  # noqa: F401  (fixture)

ROOT = Path(__file__).resolve().parent.parent
BODY = "Hi Dr. Moss, Product A works in teens. Call Jane Doe at 555-201-3344 or jane@example.org."
# What must never reach telemetry: words and whole values from the email, and its addresses. Never a
# bare digit run such as "555": a random check ID or a timing can contain one.
WORDS = ("Moss", "teens", "Jane", "555-201-3344", "jane@example.org", "example.com", "example.org", "Product",
         "Hello", "Thursday", "@")
TRACEPARENT = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-[0-9a-f]{2}$")


class Memory(SpanExporter):
    def __init__(self):
        self.spans = []

    def export(self, spans):
        self.spans.extend(spans)
        return SpanExportResult.SUCCESS

    def shutdown(self):
        pass


@pytest.fixture
def otel(monkeypatch, caplog):
    """All three signals into memory, with INFO lines logged as the gateway's main sets it."""
    monkeypatch.delenv("TELEMETRY", raising=False)
    caplog.set_level(logging.INFO)
    mem, reader, logs = Memory(), InMemoryMetricReader(), InMemoryLogRecordExporter()
    assert telemetry.setup(exporter=mem, metric_reader=reader, log_exporter=logs)
    out = SimpleNamespace(spans=mem.spans, reader=reader, logs=logs)
    yield out
    telemetry.shutdown()


def by_name(spans, name):
    return [s for s in spans if s.name == name]


def metrics(reader) -> dict:
    """{metric name: [(attributes, value)]}; value is the sum for a counter, the count for a histogram."""
    out: dict = {}
    data = reader.get_metrics_data()
    for rm in data.resource_metrics if data else []:
        for sm in rm.scope_metrics:
            for m in sm.metrics:
                for p in m.data.data_points:
                    value = getattr(p, "value", None)
                    out.setdefault(m.name, []).append((dict(p.attributes), p.count if value is None else value))
    return out


def no_text(otel):
    """Nothing from the email, and no address, in any span, metric or log the exporters got."""
    for s in otel.spans:
        assert not s.events and not s.status.description
        for k, v in s.attributes.items():
            assert telemetry.allowed(k, v), (s.name, k, v)
        blob = json.dumps({"name": s.name, "attrs": dict(s.attributes)})
        for word in WORDS:
            assert word not in blob, (s.name, word)
    for name, points in metrics(otel.reader).items():
        for attrs, _ in points:
            assert set(attrs) <= set(telemetry.METRICS[name][3]), (name, attrs)
            for word in WORDS:
                assert word not in json.dumps(attrs), (name, word)
    for r in otel.logs.get_finished_logs():
        rec = r.log_record
        for k, v in (rec.attributes or {}).items():
            assert telemetry.allowed(k, v), (rec.body, k, v)
        blob = json.dumps({"body": rec.body, "attrs": dict(rec.attributes or {})})
        for word in WORDS:
            assert word not in blob, (rec.body, word)


# ---------------------------------------------------------------- switch

def test_on_with_a_connection_string_and_off_with_telemetry_off(monkeypatch):
    monkeypatch.delenv("TELEMETRY", raising=False)
    monkeypatch.delenv("APPLICATIONINSIGHTS_CONNECTION_STRING", raising=False)
    assert not telemetry.wanted()
    monkeypatch.setenv("APPLICATIONINSIGHTS_CONNECTION_STRING", "InstrumentationKey=x")
    assert telemetry.wanted()
    monkeypatch.setenv("TELEMETRY", "off")
    assert not telemetry.wanted()
    assert not telemetry.setup() and not telemetry.enabled() and model.trace_call is None


def test_a_bad_setting_leaves_telemetry_off(monkeypatch):
    monkeypatch.delenv("TELEMETRY", raising=False)
    monkeypatch.setenv("APPLICATIONINSIGHTS_CONNECTION_STRING", "not a connection string")
    assert not telemetry.setup() and not telemetry.enabled()
    assert not any(isinstance(h, telemetry._LogBridge) for h in logging.getLogger().handlers)


def test_off_every_helper_is_a_no_op():
    assert not telemetry.enabled()
    with telemetry.email_check() as sp, telemetry.child("check") as c:
        sp.set(outcome="send")
        c.error("x")
        assert sp.inject() == {} and telemetry.carrier() == {}
    telemetry.count("gateway.emails", outcome="send")
    telemetry.record("gateway.email.duration", 1.0)


# ---------------------------------------------------------------- traces

def test_one_trace_per_email_with_a_span_per_step(gateway, otel):  # noqa: F811
    h, port = gateway()
    send(port, BODY)
    send(port, "Thursday at 3 works for me. See you then.")
    held, sent = by_name(otel.spans, "check email")
    assert held.attributes["gateway.outcome"] == "hold" and held.attributes["gateway.reply_code"] == 250
    assert len(held.attributes["gateway.check_id"]) == 36 and held.attributes["gateway.pack"].startswith("pharma")
    assert held.attributes["gateway.pack_version"]
    assert sent.attributes["gateway.outcome"] == "send" and sent.attributes["gateway.route"] == "send"
    for root, step in ((held, "hold write"), (sent, "relay")):
        kids = [s for s in otel.spans if s.parent is not None and s.parent.span_id == root.context.span_id]
        assert {s.name for s in kids} >= {"check", step}
        assert all(s.context.trace_id == root.context.trace_id for s in kids)
    no_text(otel)


def test_451_carries_its_cause_and_counts_as_a_tempfail(gateway, otel):  # noqa: F811
    h, port = gateway(client=FailingClient())
    with pytest.raises(smtplib.SMTPDataError):
        send(port, "Thursday at 3 works for me.")
    h2, port2 = gateway(delivery=BrokenRelay())
    with pytest.raises(smtplib.SMTPDataError):
        send(port2, BODY.replace("works in teens", "is on time"))
    down, relay = by_name(otel.spans, "check email")
    assert down.attributes["error.type"] == "check_unavailable" and down.attributes["gateway.reply_code"] == 451
    assert relay.attributes["gateway.error_type"] == "relay_failed"
    assert down.status.status_code.name == "ERROR"
    [failed_relay] = by_name(otel.spans, "relay")
    assert failed_relay.status.status_code.name == "ERROR"
    m = metrics(otel.reader)
    assert sorted(a["cause"] for a, _ in m["gateway.tempfails"]) == ["check_unavailable", "relay_failed"]
    assert {a["outcome"] for a, _ in m["gateway.emails"]} == {"tempfail"}
    no_text(otel)


class FakeResponse:
    def __init__(self, status, body):
        self.status_code, self._body, self.headers, self.text = status, body, {}, json.dumps(body)

    def json(self):
        return self._body


class FakeSession:
    def __init__(self, answers):
        self.answers, self.headers = list(answers), []

    def post(self, url, json=None, timeout=None, headers=None):
        self.headers.append(headers)
        return self.answers.pop(0)


def test_model_call_span_carries_its_traceparent_to_foundry(otel):
    pytest.importorskip("requests")  # the azure extra
    class Cred:
        def get_token(self, scope):
            return type("T", (), {"token": "t", "expires_on": 9e12})()
    c = FoundryDecisionClient("https://acct.services.ai.azure.com", "decision-1-1", credential=Cred())
    session = c.http._local.session = FakeSession([
        FakeResponse(200, {"model": "microsoft-decision-1.1", "answers": {}, "usage": {"input_tokens": 700,
                                                                                       "output_tokens": 0}}),
        FakeResponse(400, {"error": {"code": "content_filter", "message": "blocked: " + BODY}})])
    c.http.post(c.url, {"model": "decision-1-1", "state": BODY, "questions": {}})
    with pytest.raises(model.ModelUnavailable):
        c.http.post(c.url, {"model": "decision-1-1", "state": BODY, "questions": {}})
    ok, blocked = otel.spans
    assert ok.name == "decide decision-1-1" and ok.attributes["gen_ai.usage.input_tokens"] == 700
    assert ok.attributes["gen_ai.response.model"] == "microsoft-decision-1.1"
    assert blocked.attributes["error.type"] == "content_filter"
    tp = TRACEPARENT.match(session.headers[0]["traceparent"])
    assert tp and int(tp.group(1), 16) == ok.context.trace_id and int(tp.group(2), 16) == ok.context.span_id
    points = metrics(otel.reader)["gateway.model.duration"]
    assert sorted(a["status_code"] for a, _ in points) == [200, 400]
    assert all(a["operation"] == "decide" and a["model"] == "decision-1-1" for a, _ in points)
    no_text(otel)


def test_scrub_drops_text_events_and_status():
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.trace import Status, StatusCode
    with TracerProvider().get_tracer("t").start_as_current_span("x") as raw:
        raw.set_attribute("gateway.subject", BODY)
        raw.set_attribute("smtp.mail_from", "rep@example.com")
        raw.set_attribute("gateway.check_id", "06365393-162d-4316-bc83-4d48f9b0bf23")
        raw.record_exception(RuntimeError(BODY))
        raw.set_status(Status(StatusCode.ERROR, BODY))
    clean = telemetry.scrub(raw)
    assert dict(clean.attributes) == {"gateway.check_id": "06365393-162d-4316-bc83-4d48f9b0bf23"}
    assert not clean.events and clean.status.description is None


def test_export_failure_never_changes_the_reply(gateway, monkeypatch):  # noqa: F811
    class Boom(Memory):
        def export(self, spans):
            raise ConnectionError("ingestion down")
    monkeypatch.delenv("TELEMETRY", raising=False)
    assert telemetry.setup(exporter=Boom())
    try:
        h, port = gateway()
        send(port, "Thursday at 3 works for me. See you then.")
        assert len(h.delivery.sent) == 1
    finally:
        telemetry.shutdown()


# ---------------------------------------------------------------- the whole path: audit, notice, event

REP, DOCTOR = "sam.rivera@fernhill.example", "dr.moss@clinic.example"


def mail(text, subject="Thursday"):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = f"Sam Rivera <{REP}>", f"Dr. Ada Moss <{DOCTOR}>", subject
    m["Message-ID"] = "<e1@fernhill.example>"
    m.set_content(text)
    return bytes(m)


def test_an_event_post_joins_the_emails_trace_and_nothing_leaks(otel):
    posted = []
    sink = EventSink(StorageQueue("https://st.queue.example/cmg-events", put=lambda u, t, h: posted.append(t) or 201),
                     KeyVaultFingerprint("https://kv.vault.example/keys/k/1", sign=lambda d: hashlib.sha256(d).digest()),
                     start=False)
    pack = load_pack(PACKS / "pharma")
    notices = NoticeService(MemoryNoticeStore(), SmtpSender(MockDelivery(), "notices@fernhill.example"), pack=pack)
    notices.ready = True
    gw = GatewayHandler(Checker(pack=pack), MockDelivery(), holds=MemoryHoldStore(), audit=MemoryAudit(),
                        notices=notices, events=sink)
    for text in ("Hi Dr. Moss, does Thursday at 2 still work for a short visit?", BODY,
                 "Between us it's the safest option out there and clears skin faster than the pill they use."):
        env = SimpleNamespace(content=mail(text), mail_from=REP, rcpt_tos=[DOCTOR])
        asyncio.run(gw.handle_DATA(None, None, env))
    sink.drain()
    notices.run_once()
    roots = by_name(otel.spans, "check email")
    posts = by_name(otel.spans, "enqueue event")
    assert len(roots) == 3 and len(posts) == 3 and len(posted) == 3
    assert {p.context.trace_id for p in posts} == {r.context.trace_id for r in roots}
    for t, p in zip(posted, posts, strict=True):
        tp = TRACEPARENT.match(json.loads(base64.b64decode(t))["traceparent"])
        assert int(tp.group(1), 16) == p.context.trace_id and int(tp.group(2), 16) == p.context.span_id
    assert {s.name for s in otel.spans} >= {"check", "audit write", "relay", "notice write"}
    m = metrics(otel.reader)
    assert {a["result"] for a, _ in m["gateway.events"]} == {"queued", "sent"}
    signs = by_name(otel.spans, "fingerprint")
    assert len(signs) == 2 and {s.context.trace_id for s in signs} <= {r.context.trace_id for r in roots}
    assert {a["result"]: v for a, v in m["gateway.events.fingerprints"]} == {"signed": 2, "cached": 4}
    assert {a["outcome"] for a, _ in m["gateway.emails"]} == {"send", "return"}
    assert {(a["kind"], a["result"]) for a, _ in m["gateway.notices"]} == {("returned", "sent")}
    assert "gateway.email.duration" in m
    no_text(otel)


# ---------------------------------------------------------------- logs

def test_log_lines_carry_their_trace_and_no_text(gateway, otel):  # noqa: F811
    h, port = gateway()
    send(port, "Thursday at 3 works for me. See you then.")
    [root] = by_name(otel.spans, "check email")
    lines = [r.log_record for r in otel.logs.get_finished_logs()]
    [check] = [r for r in lines if str(r.body).startswith("check {")]
    assert check.trace_id == root.context.trace_id
    body = json.loads(check.body.removeprefix("check "))
    assert body["outcome"] == "send" and "message_id" not in body
    assert body["trace_id"] == format(root.context.trace_id, "032x")
    assert check.attributes["gateway.outcome"] == "send" and check.attributes["gateway.logger"] == "gateway"
    no_text(otel)


def test_a_log_line_keeps_codes_and_drops_addresses_text_and_people():
    rec = logging.LogRecord("gateway.officer", logging.INFO, __file__, 1, "officer decision %s for %s: %s (%s)",
                            (json.dumps({"hold": "5d0c6a1e-3f3a-4bb1-9d0e-2b1f7f0a9c11", "action": "release",
                                         "actor": "reviewer@fernhill.example", "by": "Jo Park",
                                         "message_id": "<abc@fernhill.example>", "reply": "250 2.6.0 Queued",
                                         "detail": {"note": BODY, "route": "hold_compliance"}}),
                             "rep@example.com", BODY, 42), None)
    body, attrs = telemetry.clean_log(rec)
    assert body.startswith('officer decision {"hold": "5d0c6a1e-3f3a-4bb1-9d0e-2b1f7f0a9c11", "action": "release"')
    assert body.endswith("for [redacted]: [redacted] (42)")
    assert attrs["gateway.action"] == "release" and attrs["gateway.detail.route"] == "hold_compliance"
    for word in WORDS + ("Jo Park", "Queued"):
        assert word not in body and word not in json.dumps(attrs), word


def test_only_the_gateways_own_loggers_are_exported(otel):
    logging.getLogger("mail.log").warning("MAIL FROM:<rep@example.com>")
    logging.getLogger("azure.core").warning("GET https://acct.blob.core.windows.net/holds")
    logging.getLogger("gateway.holds").warning("held %s in %s", "5d0c6a1e-3f3a-4bb1-9d0e-2b1f7f0a9c11", "hold_compliance")
    [r] = otel.logs.get_finished_logs()
    assert r.log_record.body == "held 5d0c6a1e-3f3a-4bb1-9d0e-2b1f7f0a9c11 in hold_compliance"


# ---------------------------------------------------------------- officer API

def test_an_officer_request_is_a_span_in_the_callers_trace(otel):
    store = MemoryHoldStore()
    held = store.put("hold_compliance", "rep@example.com", ["dr@example.org"], mail(BODY),
                     {"check_id": "c1", "route": "hold_compliance"})
    api = OfficerApi(store, MockDelivery(), MemoryNoticeStore(), NoAuth())
    from http.server import ThreadingHTTPServer
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(api))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    caller = "0af7651916cd43dd8448eb211c80319c"
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}/api/holds/{held.id}/release",
                                     method="POST", data=b'{"note": "fine"}',
                                     headers={"traceparent": f"00-{caller}-b7ad6b7169203331-01",
                                              "Content-Type": "application/json"})
        with urllib.request.urlopen(req) as r:
            assert r.status == 200
    finally:
        srv.shutdown()
    [sp] = by_name(otel.spans, "POST /api/holds/{id}/release")
    assert format(sp.context.trace_id, "032x") == caller and sp.parent.span_id == 0xb7ad6b7169203331
    assert sp.attributes["http.route"] == "/api/holds/{id}/release" and sp.attributes["http.response.status_code"] == 200
    assert by_name(otel.spans, "release")[0].context.trace_id == sp.context.trace_id
    [(attrs, _)] = metrics(otel.reader)["gateway.officer.duration"]
    assert attrs == {"http.request.method": "POST", "http.route": "/api/holds/{id}/release",
                     "http.response.status_code": 200}
    no_text(otel)


def test_routes_are_templates_never_ids():
    hid = "5d0c6a1e-3f3a-4bb1-9d0e-2b1f7f0a9c11"
    assert route_of(f"/api/holds/{hid}") == "/api/holds/{id}"
    assert route_of(f"/api/flagged/{hid}/review") == "/api/flagged/{id}/review"
    assert route_of("/api/audit/" + "a" * 64) == "/api/audit/{key}"
    assert route_of("/api/mine") == "/api/mine" and route_of("/rep@example.com") == "other"


# ---------------------------------------------------------------- gauges and the names table

def test_gauges_report_what_is_pending_and_a_failing_read_gives_no_value(otel):
    store = MemoryHoldStore()
    for q in ("hold_compliance", "hold_compliance", "hold_medical"):
        store.put(q, "rep@example.com", ["dr@example.org"], mail(BODY), {"check_id": "c", "route": q})
    telemetry.observe("gateway.holds.pending", lambda: pending_by_queue(store))
    telemetry.observe("gateway.approved_set.age", lambda: 1 / 0)
    m = metrics(otel.reader)
    assert sorted((a["queue"], v) for a, v in m["gateway.holds.pending"]) == [("hold_compliance", 2), ("hold_medical", 1)]
    assert "gateway.approved_set.age" not in m
    with pytest.raises(KeyError):
        telemetry.observe("gateway.emails", lambda: 1)
    telemetry._observers.clear()


def test_every_metric_is_in_the_documented_table():
    doc = (ROOT / "docs" / "observability.md").read_text()
    rows = dict(re.findall(r"^\| `(gateway\.[a-z_.]+)` \| (\w+) \|", doc, flags=re.M))
    assert rows == {name: spec[0] for name, spec in telemetry.METRICS.items()}
