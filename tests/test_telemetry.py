"""Optional tracing (gateway/telemetry.py): off by default; when on, one span per email and one per
model call, with IDs, outcome, timings, tokens and the 451 cause only. Checked on what the exporter
receives, so nothing written in the email can leave the process."""
import json
import smtplib

import pytest
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult

from checker import model
from checker.model import FailingClient, FoundryDecisionClient
from gateway import telemetry
from tests.test_gateway import BrokenRelay, gateway, send  # noqa: F401  (fixture)

BODY = "Hi Dr. Moss, Product A works in teens. Call Jane Doe at 555-201-3344 or jane@example.org."
# What must never reach a span: words and whole values from the email. Never a bare digit run such as
# "555": a random check ID or a timing can contain one, which would fail the test by chance.
WORDS = ("Moss", "teens", "Jane", "555-201-3344", "jane@example.org", "example.com", "Product", "Hello", "test@")


class Memory(SpanExporter):
    def __init__(self):
        self.spans = []

    def export(self, spans):
        self.spans.extend(spans)
        return SpanExportResult.SUCCESS

    def shutdown(self):
        pass


@pytest.fixture
def spans(monkeypatch):
    monkeypatch.delenv("TRACING", raising=False)
    mem = Memory()
    assert telemetry.setup(exporter=mem)
    yield mem.spans
    telemetry.shutdown()


def no_text(spans):
    for s in spans:
        assert not s.events and not s.status.description
        for k, v in s.attributes.items():
            assert telemetry.allowed(k, v), (s.name, k, v)
        blob = json.dumps({"name": s.name, "attrs": dict(s.attributes)})
        for word in WORDS:
            assert word not in blob, (s.name, word)


def test_off_by_default(monkeypatch):
    monkeypatch.delenv("TRACING", raising=False)
    monkeypatch.setenv("APPLICATIONINSIGHTS_CONNECTION_STRING", "InstrumentationKey=x")
    assert not telemetry.setup() and not telemetry.enabled() and model.trace_call is None


def test_one_span_per_email_with_outcome(gateway, spans):  # noqa: F811
    h, port = gateway()
    send(port, BODY)
    send(port, "Thursday at 3 works for me. See you then.")
    held, sent = spans
    assert held.name == "check email" and held.attributes["gateway.outcome"] == "hold"
    assert held.attributes["gateway.reply_code"] == 250 and len(held.attributes["gateway.check_id"]) == 36
    assert sent.attributes["gateway.outcome"] == "send" and sent.attributes["gateway.route"] == "send"
    no_text(spans)


def test_451_carries_its_cause(gateway, spans):  # noqa: F811
    h, port = gateway(client=FailingClient())
    with pytest.raises(smtplib.SMTPDataError):
        send(port, "Thursday at 3 works for me.")
    h2, port2 = gateway(delivery=BrokenRelay())
    with pytest.raises(smtplib.SMTPDataError):
        send(port2, BODY.replace("works in teens", "is on time"))
    down, relay = spans
    assert down.attributes["error.type"] == "check_unavailable" and down.attributes["gateway.reply_code"] == 451
    assert relay.attributes["gateway.error_type"] == "relay_failed"
    assert down.status.status_code.name == "ERROR"
    no_text(spans)


class FakeResponse:
    def __init__(self, status, body):
        self.status_code, self._body, self.headers, self.text = status, body, {}, json.dumps(body)

    def json(self):
        return self._body


class FakeSession:
    def __init__(self, answers):
        self.answers = list(answers)

    def post(self, url, json=None, timeout=None, headers=None):
        return self.answers.pop(0)


def test_model_call_span(spans):
    pytest.importorskip("requests")  # the azure extra
    class Cred:
        def get_token(self, scope):
            return type("T", (), {"token": "t", "expires_on": 9e12})()
    c = FoundryDecisionClient("https://acct.services.ai.azure.com", "decision-1-1", credential=Cred())
    c.http._local.session = FakeSession([
        FakeResponse(200, {"model": "microsoft-decision-1.1", "answers": {}, "usage": {"input_tokens": 700,
                                                                                       "output_tokens": 0}}),
        FakeResponse(400, {"error": {"code": "content_filter", "message": "blocked: " + BODY}})])
    c.http.post(c.url, {"model": "decision-1-1", "state": BODY, "questions": {}})
    with pytest.raises(model.ModelUnavailable):
        c.http.post(c.url, {"model": "decision-1-1", "state": BODY, "questions": {}})
    ok, blocked = spans
    assert ok.name == "decide decision-1-1" and ok.attributes["gen_ai.usage.input_tokens"] == 700
    assert ok.attributes["gen_ai.response.model"] == "microsoft-decision-1.1"
    assert blocked.attributes["error.type"] == "content_filter"
    no_text(spans)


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
    monkeypatch.delenv("TRACING", raising=False)
    assert telemetry.setup(exporter=Boom())
    try:
        h, port = gateway()
        send(port, "Thursday at 3 works for me. See you then.")
        assert len(h.delivery.sent) == 1
    finally:
        telemetry.shutdown()


def test_a_bad_setting_leaves_tracing_off(monkeypatch):
    monkeypatch.setenv("TRACING", "on")
    monkeypatch.setenv("APPLICATIONINSIGHTS_CONNECTION_STRING", "not a connection string")
    assert not telemetry.setup() and not telemetry.enabled()
