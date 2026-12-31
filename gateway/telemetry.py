"""Optional OpenTelemetry traces, exported to Application Insights (and readable from a Foundry
project connected to it).

Off unless TRACING=on and APPLICATIONINSIGHTS_CONNECTION_STRING are both set; then every helper is
a no-op and the exporter is never imported (it ships in the `azure` extra). Ingestion uses an Entra
token (the app's managed identity, AZURE_CLIENT_ID): give it Monitoring Metrics Publisher on the
Application Insights resource, which can then keep local authentication off.

One span per email (`check email`: check ID, outcome, route, model, timings, signals, and the cause
when the gateway answers 451) and one per model call (`decide <deployment>`: deployment, model
version, tokens, status, error class). What a span may carry is fixed here and checked again at
export: no email text, subject, address, Message-ID, prompt or exception message ever leaves the
process. Span events are dropped, status descriptions cleared, and any attribute not on the
allow-list, or a string value that isn't a short code, is removed.
"""
from __future__ import annotations

import contextlib
import logging
import os
import re
from collections.abc import Iterator

try:
    from opentelemetry import context as otel_context
    from opentelemetry.trace import SpanKind, Status, StatusCode
    from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
except ImportError:  # installed with the azure extra; without it every helper stays a no-op
    otel_context = SpanKind = Status = StatusCode = TraceContextTextMapPropagator = None

log = logging.getLogger("gateway.telemetry")
SERVICE = os.environ.get("OTEL_SERVICE_NAME", "context-mail-gateway")
PROVIDER = "azure.ai.openai"

_PROP = TraceContextTextMapPropagator() if TraceContextTextMapPropagator else None
_tracer = None
_provider = None

ALLOWED = frozenset({
    "gen_ai.operation.name", "gen_ai.provider.name", "gen_ai.request.model", "gen_ai.response.model",
    "gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens", "gen_ai.response.finish_reasons",
    "gen_ai.agent.id", "gen_ai.agent.name", "error.type", "http.request.method", "http.route",
    "http.response.status_code",
})
# Our own attributes start with "gateway.". A string value must be a short code or an ID: no spaces.
PREFIX = "gateway."
SAFE = re.compile(r"^[A-Za-z0-9_.:+/{}\-]{0,80}$")


def enabled() -> bool:
    return _tracer is not None


def _ok_value(v) -> bool:
    if isinstance(v, (bool, int, float)):
        return True
    if isinstance(v, str):
        return bool(SAFE.match(v))
    if isinstance(v, (list, tuple)):
        return len(v) <= 40 and all(_ok_value(x) and not isinstance(x, (list, tuple)) for x in v)
    return False


def allowed(key: str, value) -> bool:
    return (key in ALLOWED or key.startswith(PREFIX)) and _ok_value(value)


def scrub(span):
    """A copy of a finished span with only allowed attributes, no events and no status text."""
    from opentelemetry.sdk.trace import ReadableSpan
    attrs = {k: v for k, v in (span.attributes or {}).items() if allowed(k, v)}
    return ReadableSpan(name=span.name, context=span.context, parent=span.parent, resource=span.resource,
                        attributes=attrs, events=(), links=(), kind=span.kind,
                        status=Status(span.status.status_code), start_time=span.start_time,
                        end_time=span.end_time, instrumentation_scope=span.instrumentation_scope)


def _scrubbing(exporter):
    from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult

    class Scrubbed(SpanExporter):
        def export(self, spans):
            try:
                return exporter.export([scrub(s) for s in spans])
            except Exception as e:  # noqa: BLE001  a failed export is logged, never raised into a request
                log.warning('{"event": "trace_export_failed", "why": "%s"}', type(e).__name__)
                return SpanExportResult.FAILURE

        def shutdown(self):
            exporter.shutdown()

        def force_flush(self, timeout_millis: int = 30000) -> bool:
            return exporter.force_flush(timeout_millis)

    return Scrubbed()


def setup(exporter=None) -> bool:
    """Start tracing if TRACING=on and a connection string is set (or a test passes an exporter).
    Any failure here leaves tracing off and the service running."""
    try:
        return _setup(exporter)
    except Exception as e:  # noqa: BLE001
        log.warning('{"event": "tracing_unavailable", "why": "%s"}', type(e).__name__)
        return False


def _setup(exporter=None) -> bool:
    global _tracer, _provider
    cs = os.environ.get("APPLICATIONINSIGHTS_CONNECTION_STRING")
    if exporter is None and (os.environ.get("TRACING", "off").lower() != "on" or not cs):
        return False
    if _PROP is None:
        log.warning('{"event": "tracing_unavailable", "why": "opentelemetry not installed"}')
        return False
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor
    _provider = TracerProvider(resource=Resource.create({"service.name": SERVICE}))
    if exporter is None:
        os.environ.setdefault("APPLICATIONINSIGHTS_STATSBEAT_DISABLED_ALL", "true")
        from azure.identity import DefaultAzureCredential
        from azure.monitor.opentelemetry.exporter import AzureMonitorTraceExporter
        exporter = AzureMonitorTraceExporter(
            connection_string=cs, disable_offline_storage=True, tracer_provider=_provider,
            credential=DefaultAzureCredential(exclude_interactive_browser_credential=True))
        processor = BatchSpanProcessor(_scrubbing(exporter))
    else:
        processor = SimpleSpanProcessor(_scrubbing(exporter))
    _provider.add_span_processor(processor)
    _tracer = _provider.get_tracer(SERVICE)
    from checker import model
    model.trace_call = model_call
    log.info("tracing on: service %s", SERVICE)
    return True


def shutdown() -> None:
    global _tracer, _provider
    if _provider is not None:
        _provider.shutdown()
    _tracer = _provider = None
    from checker import model
    model.trace_call = None


class Span:
    """What callers may set on a span. Every method is a no-op when tracing is off."""

    def __init__(self, sp=None):
        self._sp = sp

    def set(self, **attrs) -> None:
        """Our own attributes, as gateway.<name>. Values that aren't codes, IDs or numbers are dropped."""
        if self._sp is None:
            return
        for k, v in attrs.items():
            if v is not None and _ok_value(v):
                self._sp.set_attribute(PREFIX + k, list(v) if isinstance(v, tuple) else v)

    def error(self, kind: str) -> None:
        if self._sp is None:
            return
        kind = kind if SAFE.match(kind or "") else "error"
        # error.type is the convention; Application Insights keeps standard keys out of its Properties
        # column, so the same value goes in gateway.error_type as well.
        self._sp.set_attribute("error.type", kind)
        self._sp.set_attribute(PREFIX + "error_type", kind)
        self._sp.set_status(Status(StatusCode.ERROR))

    def response(self, status_code: int, body: dict | None) -> None:
        """A model call's answer: status, model version, tokens, finish reason, or the error code."""
        if self._sp is None:
            return
        sp = self._sp
        sp.set_attribute("http.response.status_code", int(status_code))
        sp.set_attribute(PREFIX + "status_code", int(status_code))
        body = body if isinstance(body, dict) else {}
        if body.get("model") and SAFE.match(str(body["model"])):
            sp.set_attribute("gen_ai.response.model", str(body["model"]))
        usage = body.get("usage") or {}
        def first(*keys):
            return next((usage[k] for k in keys if isinstance(usage.get(k), int)), None)
        inp = first("prompt_tokens", "input_tokens", "state_tokens")
        out = first("completion_tokens", "output_tokens")
        if inp is not None:
            sp.set_attribute("gen_ai.usage.input_tokens", inp)
        if out is not None:
            sp.set_attribute("gen_ai.usage.output_tokens", out)
        reasons = [c.get("finish_reason") for c in body.get("choices") or [] if isinstance(c, dict)]
        reasons = [r for r in reasons if isinstance(r, str) and SAFE.match(r)]
        if reasons:
            sp.set_attribute("gen_ai.response.finish_reasons", reasons)
        if status_code != 200:
            code = (body.get("error") or {}).get("code") if isinstance(body.get("error"), dict) else None
            self.error(code if isinstance(code, str) and SAFE.match(code) else f"http_{status_code}")


_OFF = Span()


@contextlib.contextmanager
def _span(name: str, kind: str, attrs: dict) -> Iterator[Span]:
    if _tracer is None:
        yield _OFF
        return
    with _tracer.start_as_current_span(name, kind=getattr(SpanKind, kind), record_exception=False,
                                       set_status_on_exception=False) as sp:
        for k, v in attrs.items():
            if v is not None:
                sp.set_attribute(k, v)
        h = Span(sp)
        try:
            yield h
        except BaseException as e:
            # Keep a more precise cause already set (content_filter, http_429); else the exception's class.
            h.error((sp.attributes or {}).get("error.type") or type(e).__name__)
            raise


def model_call(step: str, url: str, body: dict | None = None):
    """One span per model call: `chat <deployment>` for the chat model, `decide <deployment>` for the
    decision model, with the step that made it (decision, cascade, free_text)."""
    deployment = (body or {}).get("model") or _deployment_of(url)
    op = "decide" if "/systemone" in url else "chat"
    return _span(f"{op} {deployment}", "CLIENT", {
        "gen_ai.operation.name": op, "gen_ai.provider.name": PROVIDER if op == "chat" else "azure.ai.inference",
        "gen_ai.request.model": deployment, PREFIX + "step": step})


def trace_id() -> str | None:
    """The current trace ID as 32 hex characters, for the log line; None when tracing is off."""
    if _tracer is None:
        return None
    from opentelemetry import trace
    ctx = trace.get_current_span().get_span_context()
    return format(ctx.trace_id, "032x") if ctx.is_valid else None


def _deployment_of(url: str) -> str:
    m = re.search(r"/deployments/([^/?]+)", url)
    return m.group(1) if m else "unknown"


def current() -> Span:
    """The span in progress (the email's, inside handle_DATA), or the no-op one."""
    if _tracer is None:
        return _OFF
    from opentelemetry import trace
    sp = trace.get_current_span()
    return Span(sp) if sp.get_span_context().is_valid else _OFF


def email_check():
    """One span per email the SMTP handler checks. The handler sets check ID, outcome, route, timings
    and, when it answers 451, the cause."""
    return _span("check email", "SERVER", {})
