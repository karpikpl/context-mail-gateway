"""OpenTelemetry traces, metrics and logs for both processes (the SMTP gateway and the officer API),
exported to Azure Monitor (Application Insights). docs/observability.md lists every name.

On when APPLICATIONINSIGHTS_CONNECTION_STRING is set; TELEMETRY=off turns it off. Without a
connection string, or without the packages (the `azure` extra), every helper here is a no-op.
Ingestion uses an Entra token (the app's managed identity, AZURE_CLIENT_ID): the identity has
Monitoring Metrics Publisher on the Application Insights resource, which keeps local
authentication off. Telemetry is never a reason to fail or delay an email: setup, recording and
export swallow their own errors, and export runs on background threads.

What leaves the process is fixed here, for all three signals. No email text, subject, address,
Message-ID, prompt or exception message:

- Spans: an allow-list of attribute keys, and string values that are short codes or IDs (no spaces,
  no "@"). Applied again at export, where span events are dropped and status text cleared.
- Metrics: each metric in METRICS names the attributes it may carry; any other is dropped.
- Logs: only the gateway's own loggers. The body is the log call's fixed template, with each
  argument kept only if it is a code, an ID or a number; a JSON argument keeps only its safe keys.
  Keys that name a person or an address (DENY) are dropped whatever their value.
"""
from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import os
import re
import time
from collections.abc import Callable, Iterator

try:
    from opentelemetry.trace import SpanKind, Status, StatusCode
    from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
except ImportError:  # installed with the azure extra; without it every helper stays a no-op
    SpanKind = Status = StatusCode = TraceContextTextMapPropagator = None

log = logging.getLogger("gateway.telemetry")
DEFAULT_SERVICE = "context-mail-gateway"
PROVIDER = "azure.ai.openai"

_PROP = TraceContextTextMapPropagator() if TraceContextTextMapPropagator else None
_tracer = None
_providers: list = []          # tracer, meter and logger providers, for shutdown
_log_handler = None
_instruments: dict = {}
_observers: dict[str, Callable] = {}
_email: contextvars.ContextVar = contextvars.ContextVar("gateway_email", default=None)

ALLOWED = frozenset({
    "gen_ai.operation.name", "gen_ai.provider.name", "gen_ai.request.model", "gen_ai.response.model",
    "gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens", "gen_ai.response.finish_reasons",
    "gen_ai.agent.id", "gen_ai.agent.name", "error.type", "http.request.method", "http.route",
    "http.response.status_code",
})
# Our own attributes start with "gateway.". A string value must be a short code or an ID: no spaces.
PREFIX = "gateway."
SAFE = re.compile(r"^[A-Za-z0-9_.:+/{}\-]{0,80}$")

# Log and JSON keys that name a person, an address or free text. Dropped whatever the value.
DENY = frozenset({
    "message_id", "peer", "by", "actor", "sender", "recipient", "recipients", "mail_from", "rcpt_tos",
    "from", "to", "cc", "bcc", "subject", "upn", "name", "note", "reviewer_note", "text", "body", "reply",
    "asserted_officer", "asserted_rep", "mailbox", "address", "email",
})
REDACTED = "[redacted]"

# name: (kind, unit, description, attributes it may carry). docs/observability.md has the same table;
# tests/test_telemetry.py checks that the two agree.
METRICS: dict[str, tuple[str, str, str, tuple[str, ...]]] = {
    "gateway.emails": ("counter", "{email}", "Emails the SMTP front answered",
                       ("outcome", "route", "reply_code")),
    "gateway.email.duration": ("histogram", "ms", "From the end of DATA to the SMTP answer, relay and stores included",
                               ("outcome",)),
    "gateway.tempfails": ("counter", "{email}", "Answers of 451: Exchange keeps the email and retries", ("cause",)),
    "gateway.model.duration": ("histogram", "ms", "One model call, rate-limit waits included",
                               ("operation", "model", "status_code")),
    "gateway.holds.pending": ("gauge", "{email}", "Held emails waiting for a reviewer (officer API)", ("queue",)),
    "gateway.notices": ("counter", "{notice}", "Notices to senders: sent, retry, failed", ("kind", "result")),
    "gateway.events": ("counter", "{event}", "Events to the CRM's queue: queued, sent, refused, retry, dropped",
                       ("kind", "result")),
    "gateway.events.queued": ("gauge", "{event}", "Events waiting in memory to be written to the queue", ()),
    "gateway.events.fingerprints": ("counter", "{address}", "Address fingerprints for events: cached, signed (Key Vault), failed",
                                    ("result",)),
    "gateway.approved_set.age": ("gauge", "s", "Seconds since the approved set was last confirmed current", ()),
    "gateway.drafts.registered": ("counter", "{draft}", "Draft registrations (POST /api/drafts)",
                                  ("outcome", "status_code")),
    "gateway.drafts.matched": ("counter", "{email}", "Emails with a draft reference, by how they matched", ("match",)),
    "gateway.officer.duration": ("histogram", "ms", "Officer API requests",
                                 ("http.request.method", "http.route", "http.response.status_code")),
}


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


# ---------------------------------------------------------------- setup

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


def wanted() -> bool:
    """On when a connection string is set, unless TELEMETRY=off."""
    if os.environ.get("TELEMETRY", "on").strip().lower() == "off":
        return False
    return bool(os.environ.get("APPLICATIONINSIGHTS_CONNECTION_STRING", "").strip())


def setup(exporter=None, metric_reader=None, log_exporter=None, service: str = DEFAULT_SERVICE) -> bool:
    """Start traces, metrics and logs (see wanted()), or with the exporters a test passes.
    Any failure here leaves telemetry off and the service running."""
    try:
        return _setup(exporter, metric_reader, log_exporter, service)
    except Exception as e:  # noqa: BLE001
        log.warning('{"event": "telemetry_unavailable", "why": "%s"}', type(e).__name__)
        shutdown()
        return False


def _sampling() -> float:
    try:
        ratio = float(os.environ.get("TELEMETRY_SAMPLING", "1.0"))
    except ValueError:
        ratio = -1.0
    if not 0.0 <= ratio <= 1.0:
        log.warning('{"event": "telemetry_sampling_ignored", "why": "not a ratio from 0 to 1"}')
        return 1.0
    return ratio


def _setup(exporter, metric_reader, log_exporter, service) -> bool:
    global _tracer, _log_handler
    test = exporter is not None or metric_reader is not None or log_exporter is not None
    if not test and not wanted():
        return False
    if _PROP is None:
        log.warning('{"event": "telemetry_unavailable", "why": "opentelemetry not installed"}')
        return False
    from opentelemetry.sdk._logs import LoggerProvider
    from opentelemetry.sdk._logs.export import BatchLogRecordProcessor, SimpleLogRecordProcessor
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor

    name = os.environ.get("OTEL_SERVICE_NAME") or service
    resource = Resource.create({"service.name": name, "service.version": os.environ.get("GIT_COMMIT") or "unknown"})
    if test:
        tracer_provider = TracerProvider(resource=resource)
        if exporter is not None:
            tracer_provider.add_span_processor(SimpleSpanProcessor(_scrubbing(exporter)))
        readers = [metric_reader] if metric_reader is not None else []
        log_processor = SimpleLogRecordProcessor(log_exporter) if log_exporter is not None else None
    else:
        os.environ.setdefault("APPLICATIONINSIGHTS_STATSBEAT_DISABLED_ALL", "true")
        from azure.identity import DefaultAzureCredential
        from azure.monitor.opentelemetry.exporter import (
            ApplicationInsightsSampler,
            AzureMonitorLogExporter,
            AzureMonitorMetricExporter,
            AzureMonitorTraceExporter,
        )
        cs = os.environ["APPLICATIONINSIGHTS_CONNECTION_STRING"].strip()
        cred = DefaultAzureCredential(exclude_interactive_browser_credential=True)
        common = {"connection_string": cs, "credential": cred, "disable_offline_storage": True}
        tracer_provider = TracerProvider(resource=resource, sampler=ApplicationInsightsSampler(_sampling()))
        tracer_provider.add_span_processor(BatchSpanProcessor(_scrubbing(
            AzureMonitorTraceExporter(tracer_provider=tracer_provider, **common))))
        every = int(float(os.environ.get("TELEMETRY_METRIC_SECONDS", "60")) * 1000)
        readers = [PeriodicExportingMetricReader(AzureMonitorMetricExporter(**common), export_interval_millis=every)]
        log_processor = BatchLogRecordProcessor(AzureMonitorLogExporter(**common))

    _providers.append(tracer_provider)
    meter_provider = MeterProvider(resource=resource, metric_readers=readers)
    _providers.append(meter_provider)
    _make_instruments(meter_provider.get_meter(name))
    if log_processor is not None:
        logger_provider = LoggerProvider(resource=resource)
        logger_provider.add_log_record_processor(log_processor)
        _providers.append(logger_provider)
        _log_handler = _LogBridge(logger_provider)
        logging.getLogger().addHandler(_log_handler)
    _tracer = tracer_provider.get_tracer(name)
    from checker import agent_identity, model
    model.trace_call = model_call
    agent_identity.trace_token = agent_token
    log.info("telemetry on: service %s", name)
    return True


def shutdown() -> None:
    global _tracer, _log_handler
    if _log_handler is not None:
        logging.getLogger().removeHandler(_log_handler)
    for p in reversed(_providers):
        try:
            p.shutdown()
        except Exception:  # noqa: BLE001,S110  shutting down; nothing left to tell
            pass
    _providers.clear()
    _instruments.clear()
    _tracer = _log_handler = None
    from checker import agent_identity, model
    model.trace_call = None
    agent_identity.trace_token = None


# ---------------------------------------------------------------- metrics

def _make_instruments(meter) -> None:
    for name, (kind, unit, desc, _) in METRICS.items():
        if kind == "counter":
            _instruments[name] = meter.create_counter(name, unit=unit, description=desc)
        elif kind == "histogram":
            _instruments[name] = meter.create_histogram(name, unit=unit, description=desc)
        else:
            _instruments[name] = meter.create_observable_gauge(name, callbacks=[_gauge_callback(name)],
                                                               unit=unit, description=desc)


def _metric_attrs(name: str, attrs: dict) -> dict:
    keys = METRICS[name][3]
    return {k: v for k, v in attrs.items() if k in keys and v is not None and _ok_value(v)}


def count(name: str, n: int = 1, attrs: dict | None = None, **kw) -> None:
    """Add to a counter in METRICS. A no-op when telemetry is off; never raises."""
    inst = _instruments.get(name)
    if inst is None:
        return
    try:
        inst.add(n, _metric_attrs(name, {**(attrs or {}), **kw}))
    except Exception:  # noqa: BLE001,S110  a metric is never a reason to fail an email
        pass


def record(name: str, value: float, attrs: dict | None = None, **kw) -> None:
    """Record a histogram value in METRICS. A no-op when telemetry is off; never raises."""
    inst = _instruments.get(name)
    if inst is None:
        return
    try:
        inst.record(value, _metric_attrs(name, {**(attrs or {}), **kw}))
    except Exception:  # noqa: BLE001,S110
        pass


def observe(name: str, fn: Callable) -> None:
    """The value of a gauge in METRICS, read at each export: fn() returns a number, None (no value),
    or a list of (number, attributes)."""
    if name not in METRICS or METRICS[name][0] != "gauge":
        raise KeyError(name)
    _observers[name] = fn


def _gauge_callback(name: str):
    def callback(_options):
        from opentelemetry.metrics import Observation
        fn = _observers.get(name)
        if fn is None:
            return []
        try:
            got = fn()
        except Exception as e:  # noqa: BLE001  a store that can't be read now gives no value, not an error
            log.warning('{"event": "gauge_unavailable", "metric": "%s", "why": "%s"}', name, type(e).__name__)
            return []
        if got is None:
            return []
        if isinstance(got, (int, float)):
            return [Observation(got, {})]
        return [Observation(v, _metric_attrs(name, a or {})) for v, a in got]
    return callback


# ---------------------------------------------------------------- spans

class Span:
    """What callers may set on a span. Every method is a no-op when telemetry is off."""

    def __init__(self, sp=None):
        self._sp = sp
        self.facts: dict = {}

    def set(self, **attrs) -> None:
        """Our own attributes, as gateway.<name>. Values that aren't codes, IDs or numbers are dropped."""
        if self._sp is None:
            return
        for k, v in attrs.items():
            if v is not None and _ok_value(v):
                self.facts[k] = v
                self._sp.set_attribute(PREFIX + k, list(v) if isinstance(v, tuple) else v)

    def error(self, kind: str) -> None:
        if self._sp is None:
            return
        kind = kind if SAFE.match(kind or "") else "error"
        self.facts["error_type"] = kind
        # error.type is the convention; Application Insights keeps standard keys out of its Properties
        # column, so the same value goes in gateway.error_type as well.
        self._sp.set_attribute("error.type", kind)
        self._sp.set_attribute(PREFIX + "error_type", kind)
        self._sp.set_status(Status(StatusCode.ERROR))

    def status(self, code: int) -> None:
        """An HTTP answer: http.response.status_code, and an error for a 5xx."""
        if self._sp is None:
            return
        self.facts["status_code"] = int(code)
        self._sp.set_attribute("http.response.status_code", int(code))
        self._sp.set_attribute(PREFIX + "status_code", int(code))
        if code >= 500:
            self.error(f"http_{int(code)}")

    def inject(self) -> dict:
        """W3C trace context headers (traceparent) for an outgoing call made inside this span."""
        if self._sp is None or _PROP is None:
            return {}
        from opentelemetry import trace
        headers: dict = {}
        _PROP.inject(headers, context=trace.set_span_in_context(self._sp))
        return headers

    def response(self, status_code: int, body: dict | None) -> None:
        """A model call's answer: status, model version, tokens, finish reason, or the error code."""
        if self._sp is None:
            return
        sp = self._sp
        self.facts["status_code"] = int(status_code)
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
def _span(name: str, kind: str, attrs: dict, context=None) -> Iterator[Span]:
    if _tracer is None:
        yield _OFF
        return
    with _tracer.start_as_current_span(name, context=context, kind=getattr(SpanKind, kind), record_exception=False,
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


def _ours_attrs(attrs: dict) -> dict:
    return {PREFIX + k: v for k, v in attrs.items() if v is not None and _ok_value(v)}


def child(name: str, span_kind: str = "INTERNAL", **attrs):
    """A step inside the current span: check, draft lookup, audit write, relay, hold write, notice write."""
    return _span(name, span_kind, _ours_attrs(attrs))


@contextlib.contextmanager
def model_call(step: str, url: str, body: dict | None = None):
    """One span per model call: `chat <deployment>` for the chat model, `decide <deployment>` for the
    decision model, with the step that made it (decision, cascade, free_text). The request carries
    its traceparent, so a call to Foundry joins the email's trace."""
    deployment = (body or {}).get("model") or _deployment_of(url)
    op = "decide" if "/systemone" in url else "chat"
    t0 = time.monotonic()
    with _span(f"{op} {deployment}", "CLIENT", {
            "gen_ai.operation.name": op, "gen_ai.provider.name": PROVIDER if op == "chat" else "azure.ai.inference",
            "gen_ai.request.model": deployment, PREFIX + "step": step}) as h:
        try:
            yield h
        finally:
            record("gateway.model.duration", (time.monotonic() - t0) * 1000, operation=op,
                   model=deployment, status_code=h.facts.get("status_code", 0))


def agent_token(api: str, agent_id: str, agent_name: str):
    """One span per token the check asks the Auth SDK sidecar for (checker/agent_identity.py): which
    agent, for which API, and the outcome. Never the token."""
    return _span(f"agent_token {api}", "CLIENT", {
        "gen_ai.agent.id": agent_id if _ok_value(agent_id) else None,
        "gen_ai.agent.name": agent_name if _ok_value(agent_name) else None,
        PREFIX + "api": api, PREFIX + "token_source": "entra_sidecar"})


@contextlib.contextmanager
def email_check():
    """One span per email the SMTP handler checks. The handler sets check ID, outcome, route, pack,
    timings and, when it answers 451, the cause. Its metrics are recorded when the span ends."""
    if _tracer is None:
        yield _OFF
        return
    t0 = time.monotonic()
    with _span("check email", "SERVER", {}) as h:
        token = _email.set(h)
        try:
            yield h
        finally:
            _email.reset(token)
            f = h.facts
            code = f.get("reply_code")
            tempfail = code in (None, 451)
            outcome = "tempfail" if tempfail else f.get("outcome") or "other"
            count("gateway.emails", outcome=outcome, route=None if tempfail else f.get("route"), reply_code=code or 451)
            record("gateway.email.duration", (time.monotonic() - t0) * 1000, outcome=outcome)
            if tempfail:
                count("gateway.tempfails", cause=f.get("error_type") or "smtp_session_error")


@contextlib.contextmanager
def request(method: str, route: str, headers=None):
    """One span per officer API request, joined to the caller's trace when it sends a traceparent.
    `route` is the path template (/api/holds/{id}), never the path itself."""
    context = None
    if _tracer is not None and headers is not None:
        context = _PROP.extract({str(k).lower(): v for k, v in dict(headers).items()})
    t0 = time.monotonic()
    with _span(f"{method} {route}", "SERVER", {"http.request.method": method, "http.route": route},
               context=context) as h:
        try:
            yield h
        finally:
            record("gateway.officer.duration", (time.monotonic() - t0) * 1000,
                   {"http.request.method": method, "http.route": route,
                    "http.response.status_code": h.facts.get("status_code", 0)})


def carrier() -> dict:
    """The current trace context as headers, kept with work done later on another thread."""
    if _tracer is None:
        return {}
    from opentelemetry import trace
    sp = trace.get_current_span()
    return Span(sp).inject() if sp.get_span_context().is_valid else {}


def linked(name: str, span_kind: str, saved: dict | None, **attrs):
    """A span for work done later on another thread (an event post), in the trace that queued it."""
    context = _PROP.extract(saved) if (_tracer is not None and saved) else None
    return _span(name, span_kind, _ours_attrs(attrs), context=context)


def trace_id() -> str | None:
    """The current trace ID as 32 hex characters, for the log line; None when telemetry is off."""
    if _tracer is None:
        return None
    from opentelemetry import trace
    ctx = trace.get_current_span().get_span_context()
    return format(ctx.trace_id, "032x") if ctx.is_valid else None


def _deployment_of(url: str) -> str:
    m = re.search(r"/deployments/([^/?]+)", url)
    return m.group(1) if m else "unknown"


def current() -> Span:
    """The email's span inside handle_DATA; else the span in progress, or the no-op one."""
    h = _email.get()
    if h is not None:
        return h
    if _tracer is None:
        return _OFF
    from opentelemetry import trace
    sp = trace.get_current_span()
    return Span(sp) if sp.get_span_context().is_valid else _OFF


# ---------------------------------------------------------------- logs

def _ours(name: str) -> bool:
    """The gateway's own loggers. Not the SDKs' (they log URLs and hosts), not aiosmtpd's (it logs
    SMTP commands, addresses included), not this module's (an export failure must not loop)."""
    return (name == "gateway" or name.startswith(("gateway.", "checker"))) and name != "gateway.telemetry"


def _clean_json(d: dict, prefix: str, attrs: dict, depth: int = 0) -> dict:
    out = {}
    for k, v in d.items():
        if not isinstance(k, str) or k.lower() in DENY or not SAFE.match(k):
            continue
        if isinstance(v, dict):
            if depth < 1:
                out[k] = _clean_json(v, f"{prefix}{k}.", attrs, depth + 1)
            continue
        if v is None:
            out[k] = None
        elif _ok_value(v):
            out[k] = v
            attrs[prefix + k] = list(v) if isinstance(v, tuple) else v
    return out


def _clean_arg(a, attrs: dict):
    if isinstance(a, (bool, int, float)):
        return a
    if isinstance(a, str):
        s = a.strip()
        if s.startswith("{"):
            try:
                d = json.loads(s)
            except ValueError:
                d = None
            if isinstance(d, dict):
                return json.dumps(_clean_json(d, PREFIX, attrs))
        if SAFE.match(a):
            return a
    return REDACTED


def clean_log(record: logging.LogRecord) -> tuple[str, dict]:
    """(body, attributes) of a log record as it may leave the process."""
    attrs: dict = {PREFIX + "logger": record.name}
    msg = record.msg if isinstance(record.msg, str) else REDACTED
    args = record.args
    if isinstance(args, tuple) and args:
        cleaned = tuple(_clean_arg(a, attrs) for a in args)
        try:
            body = msg % cleaned
        except (TypeError, ValueError):
            body = msg
    else:
        body = msg   # a fixed template: every log call in gateway/ and checker/ passes values as arguments
    if record.exc_info and record.exc_info[0] is not None:
        attrs["error.type"] = attrs[PREFIX + "error_type"] = record.exc_info[0].__name__
    return body, {k: v for k, v in attrs.items() if allowed(k, v)}


class _LogBridge(logging.Handler):
    """The gateway's log lines as OpenTelemetry log records, with the trace and span of the call
    that logged them, so a line in Application Insights opens its email's trace."""

    def __init__(self, provider):
        super().__init__(logging.INFO)
        self._provider = provider

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if not _ours(record.name):
                return
            from opentelemetry._logs import SeverityNumber
            body, attrs = clean_log(record)
            severity = (SeverityNumber.ERROR if record.levelno >= logging.ERROR else
                        SeverityNumber.WARN if record.levelno >= logging.WARNING else
                        SeverityNumber.INFO if record.levelno >= logging.INFO else SeverityNumber.DEBUG)
            self._provider.get_logger(record.name).emit(
                timestamp=int(record.created * 1e9), observed_timestamp=time.time_ns(),
                severity_number=severity, severity_text=record.levelname, body=body, attributes=attrs)
        except Exception:  # noqa: BLE001,S110  logging must never raise into the caller
            pass
