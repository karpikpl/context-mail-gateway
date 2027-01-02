"""The check's own agent identity (checker/agent_identity.py): the model clients take the agent's token
from the Auth SDK sidecar on loopback when both settings are there, and the app's credential when
neither is. No token from the sidecar is a 451: nothing sent, held or recorded. The token never
reaches telemetry."""
import base64
import io
import json
import smtplib
import urllib.error

import pytest

from checker import agent_identity
from checker.agent_identity import AgentTokenUnavailable, SidecarCredential, credential_from_env
from checker.check import Checker
from checker.model import FoundryDecisionClient, ModelUnavailable, client_from_env
from tests.test_fail_closed import gateway, send  # noqa: F401  (fixture)

AGENT = "00000000-0000-0000-0000-00000000a9e1"


def jwt(exp: int) -> str:
    part = base64.urlsafe_b64encode(json.dumps({"exp": exp, "azp": AGENT}).encode()).decode().rstrip("=")
    return f"eyJhbGciOiJub25lIn0.{part}.c2ln"


class Answer:
    def __init__(self, status, body):
        self.status, self._body = status, json.dumps(body).encode()

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Sidecar:
    """Stands in for the sidecar: records the URLs asked for and answers as told."""

    def __init__(self, answer=None, error=None):
        self.answer, self.error, self.urls = answer, error, []

    def __call__(self, req, timeout=None):
        self.urls.append(req.full_url)
        if self.error is not None:
            raise self.error
        return self.answer


def test_the_agents_token_comes_from_the_sidecar_for_the_named_agent():
    token = jwt(2_000_000_000)
    side = Sidecar(Answer(200, {"authorizationHeader": f"Bearer {token}"}))
    cred = SidecarCredential("http://127.0.0.1:5000", AGENT, "check-agent", opener=side)
    t = cred.get_token("https://cognitiveservices.azure.com/.default")
    assert t.token == token and t.expires_on == 2_000_000_000
    assert side.urls == [f"http://127.0.0.1:5000/AuthorizationHeaderUnauthenticated/foundry?AgentIdentity={AGENT}"]


def test_a_sidecar_that_isnt_on_loopback_is_refused_at_start():
    with pytest.raises(SystemExit):
        SidecarCredential("http://sidecar.example:5000", AGENT)


@pytest.mark.parametrize("side", [
    Sidecar(error=urllib.error.HTTPError("u", 500, "x", {}, io.BytesIO())),
    Sidecar(error=ConnectionRefusedError()),
    Sidecar(Answer(200, {"nothing": "here"})),
    Sidecar(Answer(200, {"authorizationHeader": "Basic abc"})),
])
def test_no_token_from_the_sidecar_is_an_error(side):
    with pytest.raises(AgentTokenUnavailable):
        SidecarCredential("http://localhost:5000", AGENT, opener=side).get_token("s")


def test_without_the_settings_the_app_keeps_its_own_credential(monkeypatch):
    monkeypatch.delenv("AGENT_ID_SIDECAR_URL", raising=False)
    monkeypatch.delenv("CHECK_AGENT_ID", raising=False)
    assert credential_from_env() is None


def test_one_setting_without_the_other_stops_the_start(monkeypatch):
    monkeypatch.setenv("AGENT_ID_SIDECAR_URL", "http://127.0.0.1:5000")
    monkeypatch.delenv("CHECK_AGENT_ID", raising=False)
    with pytest.raises(SystemExit):
        credential_from_env()


def test_with_both_settings_the_decision_client_calls_as_the_agent(monkeypatch):
    monkeypatch.setenv("AGENT_ID_SIDECAR_URL", "http://127.0.0.1:5000")
    monkeypatch.setenv("CHECK_AGENT_ID", AGENT)
    monkeypatch.setenv("FOUNDRY_ENDPOINT", "https://acct.services.ai.example")
    monkeypatch.setenv("DECISION_DEPLOYMENT", "decision-1-1")
    c = client_from_env("decision")
    assert isinstance(c.http.credential, SidecarCredential) and c.http.credential.agent_id == AGENT


def test_no_agent_token_is_451_and_nothing_is_sent_held_or_recorded(gateway):  # noqa: F811
    pytest.importorskip("requests")  # the azure extra
    cred = SidecarCredential("http://127.0.0.1:5000", AGENT, opener=Sidecar(error=ConnectionRefusedError()))
    client = FoundryDecisionClient("https://acct.services.ai.example", "decision-1-1", timeout=2, credential=cred)
    h, port = gateway(client=client)
    with pytest.raises(smtplib.SMTPDataError) as e:
        send(port)
    assert e.value.smtp_code == 451
    assert h.delivery.sent == [] and h.holds.pending() == [] and list(h.records) == []


def test_the_model_client_turns_a_missing_token_into_model_unavailable():
    pytest.importorskip("requests")
    cred = SidecarCredential("http://127.0.0.1:5000", AGENT, opener=Sidecar(Answer(200, {})))
    c = FoundryDecisionClient("https://acct.services.ai.example", "decision-1-1", timeout=2, credential=cred)
    with pytest.raises(ModelUnavailable):
        c.ask("hello", Checker().pack)


def test_the_token_span_names_the_agent_and_never_carries_the_token(monkeypatch):
    pytest.importorskip("opentelemetry.sdk")
    from gateway import telemetry
    from tests.test_telemetry import Memory
    mem = Memory()
    monkeypatch.delenv("TELEMETRY", raising=False)
    assert telemetry.setup(exporter=mem)
    try:
        assert agent_identity.trace_token is telemetry.agent_token
        token = jwt(2_000_000_000)
        SidecarCredential("http://127.0.0.1:5000", AGENT, "check-agent",
                          opener=Sidecar(Answer(200, {"authorizationHeader": f"Bearer {token}"}))).get_token("s")
        with pytest.raises(AgentTokenUnavailable):
            SidecarCredential("http://127.0.0.1:5000", AGENT, "check-agent",
                              opener=Sidecar(error=urllib.error.HTTPError("u", 503, "x", {}, io.BytesIO()))).get_token("s")
    finally:
        telemetry.shutdown()
    assert agent_identity.trace_token is None
    ok, failed = [s for s in mem.spans if s.name == "agent_token foundry"]
    assert ok.attributes["gen_ai.agent.id"] == AGENT and ok.attributes["gen_ai.agent.name"] == "check-agent"
    assert ok.attributes["http.response.status_code"] == 200
    assert failed.attributes["error.type"] == "sidecar_503"
    for s in mem.spans:
        blob = json.dumps(dict(s.attributes))
        assert "eyJ" not in blob and "Bearer" not in blob
        assert all(telemetry.allowed(k, v) for k, v in s.attributes.items())
