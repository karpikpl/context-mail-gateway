# Observability

Both apps, the SMTP gateway and the officer API, send traces, metrics and logs with OpenTelemetry to Application Insights. The code is in [`gateway/telemetry.py`](../gateway/telemetry.py); the tests are in [`tests/test_telemetry.py`](../tests/test_telemetry.py).

## Turning it on and off

Telemetry is on when `APPLICATIONINSIGHTS_CONNECTION_STRING` is set. `azd up` creates a workspace-based Application Insights resource (`appi-cmg-<suffix>`, azd output `APPLICATION_INSIGHTS_NAME`) in the gateway's Log Analytics workspace and sets the connection string on both apps, so a deployment sends telemetry from its first email.

| Setting | Default | What it does |
| --- | --- | --- |
| `APPLICATIONINSIGHTS_CONNECTION_STRING` | none | Where to send. Unset: every telemetry call is a no-op |
| `TELEMETRY` | `on` | `off` turns telemetry off with a connection string set, for local runs |
| `TELEMETRY_SAMPLING` | `1.0` | Share of traces kept, from 0 to 1 (azd setting `TELEMETRY_SAMPLING`). Metrics and log lines are not sampled |
| `TELEMETRY_METRIC_SECONDS` | `60` | How often metrics are sent |
| `OTEL_SERVICE_NAME` | `context-mail-gateway`, `context-mail-gateway-officer` | The role name in Application Insights. Bicep sets `cmg-gateway` and `cmg-officer` |

The apps send with their managed identity. The identity has Monitoring Metrics Publisher on the Application Insights resource only, and the resource has local authentication off, so the connection string alone lets no one send to it.

Telemetry never changes what happens to an email. Setup, every recording call and every export catch their own errors; a failed setup leaves telemetry off and the app running; export runs on background threads. `test_export_failure_never_changes_the_reply` and `test_a_bad_setting_leaves_telemetry_off` prove it.

## What is never sent

No email text, subject, address, Message-ID, prompt, model answer, reviewer note or exception message leaves the process, in any of the three signals.

- **Spans** carry only allow-listed keys (`gen_ai.*`, `http.*`, `error.type`, and the gateway's own `gateway.*`), and a string value only when it is a short code or an ID: no spaces, no `@`. The check runs again at export, where span events are dropped and status text is cleared.
- **Metrics** carry only the attributes their row in the table below names.
- **Logs** come only from the gateway's own loggers (`gateway*`, `checker*`), never from the Azure SDKs or aiosmtpd, which log URLs and SMTP commands. The body is the log call's fixed template; each argument is kept only when it is a code, an ID or a number, and becomes `[redacted]` otherwise. A JSON argument keeps its safe keys; keys that name a person or an address (`message_id`, `by`, `actor`, `upn`, `sender`, `recipients`, `note` and others) are dropped whatever their value.

`no_text` in the tests reads every span, metric point and log record the in-memory exporters received, after an email is sent, held, returned by notice and posted to a CRM, and after an officer release, and fails on any word of the email, any address or any `@`.

The container's console log in `ContainerAppConsoleLogs` is the operator's log and keeps the Message-ID, so an operator can match a user's report. The copy in Application Insights does not.

## Traces

One trace per email. The SMTP session has no incoming trace context, so each email starts one. Each step is a child span.

| Span | Kind | App | Attributes |
| --- | --- | --- | --- |
| `check email` | Server (request) | gateway | `gateway.check_id`, `outcome`, `route`, `pack`, `pack_version`, `model`, `model_called`, `latency_ms`, `model_ms`, `signals`, `flags`, `registration`, `reply_code`; on a `451`, `error.type` and `gateway.error_type` with the cause |
| `check` | Internal | gateway | The check itself; the model call and the draft lookup are its children |
| `draft lookup` | Internal | gateway | `gateway.match`: how a draft reference matched its registration |
| `decide <deployment>`, `chat <deployment>` | Client (dependency) | both | `gen_ai.operation.name`, `gen_ai.provider.name`, `gen_ai.request.model`, `gen_ai.response.model`, token counts, `http.response.status_code`, `gateway.step`, `gateway.rate_limit_retries`, `error.type` |
| `agent_token foundry` | Client | gateway | Only with the check's agent identity ([agent-identity.md](agent-identity.md)): one per token the Auth SDK sidecar gives, a child of the model call that needed it. `gen_ai.agent.id`, `gen_ai.agent.name`, `gateway.api`, `gateway.token_source`, `http.response.status_code`, `error.type`. Never the token |
| `audit write` | Internal | gateway | Fails the email with `451` when it fails |
| `relay` | Client | gateway | `gateway.transport` (`SmtpRelay`, `GraphRelay`) |
| `hold write`, `notice write` | Internal | gateway | |
| `enqueue event` | Producer | both | `gateway.kind`, `gateway.event_id`, `gateway.check_id`, `http.response.status_code`. Written to the Storage queue later by the events worker, in the trace of the email or decision that queued it |
| `fingerprint` | Client | both | `gateway.key` (`address-fingerprint`). Key Vault's HS256 sign of one address, a child of `enqueue event`; only when the address isn't in the worker's cache |
| `<METHOD> <route>` | Server (request) | officer | `http.request.method`, `http.route` (a template such as `/api/holds/{id}/release`, never an ID), `http.response.status_code` |
| `draft register` | Internal | officer | `gateway.check_id`, `outcome`, `registered`, `status_code`; the draft's check and model call are its children |
| `release` | Client | officer | `gateway.hold_id`; the relay of a released email |

W3C trace context goes both ways:

- The model call sends `traceparent`, so Foundry's own telemetry can join the email's trace.
- Each event carries `traceparent` in the queue message, so a CRM can join it.
- The officer API reads `traceparent` from the caller, so a review screen's or CRM's request and the gateway's work on it are one trace.

The `check` log line in the console log carries `trace_id` when telemetry is on, so a console line leads to its trace.

## Metrics

| Metric | Kind | Unit | Attributes | What it counts |
| --- | --- | --- | --- | --- |
| `gateway.emails` | counter | `{email}` | `outcome` (`send`, `return`, `hold`, `refused_tenant`, `tempfail`), `route`, `reply_code` | Emails the SMTP front answered |
| `gateway.email.duration` | histogram | ms | `outcome` | From the end of DATA to the SMTP answer, relay and stores included |
| `gateway.tempfails` | counter | `{email}` | `cause` (`check_unavailable`, `check_failed:<class>`, `audit_write_failed`, `relay_failed`, `notice_write_failed`, `hold_write_failed`, `smtp_session_error`) | Answers of `451`: Exchange keeps the email and retries |
| `gateway.model.duration` | histogram | ms | `operation` (`decide`, `chat`), `model` (the deployment), `status_code` | One model call, rate-limit waits included |
| `gateway.holds.pending` | gauge | `{email}` | `queue` | Held emails waiting for a reviewer. Reported by the officer API, which reads the hold store once per export |
| `gateway.notices` | counter | `{notice}` | `kind` (`returned`, `held`), `result` (`sent`, `retry`, `failed`) | Notices to senders |
| `gateway.events` | counter | `{event}` | `kind` (`checked`, `decided`, ...), `result` (`queued`, `sent`, `refused`, `retry`, `dropped`) | Events to a CRM's queue ([events.md](events.md)). `dropped` has an alert |
| `gateway.events.queued` | gauge | `{event}` | none | Events waiting in memory to be written to the queue |
| `gateway.events.fingerprints` | counter | `{address}` | `result` (`cached`, `signed`, `failed`) | Address fingerprints for events: from the worker's cache, or signed by Key Vault |
| `gateway.approved_set.age` | gauge | s | none | Seconds since the approved set was last confirmed current ([approved-set.md](approved-set.md)); with `APPROVED_SET_URL` only |
| `gateway.drafts.registered` | counter | `{draft}` | `outcome`, `status_code` | Draft registrations, `POST /api/drafts` |
| `gateway.drafts.matched` | counter | `{email}` | `match` (`unchanged`, `added`, `not_found`, `expired`, `other_sender`, `other_recipient`, `other_pack`, `store_unavailable`, `not_configured`) | Emails with a draft reference, by how they matched ([draft-registration.md](draft-registration.md)) |
| `gateway.officer.duration` | histogram | ms | `http.request.method`, `http.route`, `http.response.status_code` | Officer API requests |

A test checks that this table and `METRICS` in the code list the same names and kinds.

## Logs

Every log line of the gateway's own loggers goes to Application Insights as a log record (table `AppTraces`, or `traces` in the Application Insights view) with the trace and span of the call that logged it. `Properties` holds `gateway.logger`, and one `gateway.<key>` per safe key of a JSON argument. For example, the `check {...}` line gives `gateway.check_id`, `gateway.outcome`, `gateway.route` and `gateway.model_ms`.

## Querying in Application Insights

Open the resource in the portal. **Application map** shows `cmg-gateway` and `cmg-officer` and their outgoing calls: the model, the relay and the CRM. **Transaction search** finds one email by `gateway.check_id` and opens its whole trace. **Logs** takes the queries below. In the workspace, the tables are `AppRequests`, `AppDependencies`, `AppTraces` and `AppMetrics`; in the Application Insights view they are `requests`, `dependencies`, `traces` and `customMetrics`, with slightly different column names.

Emails by outcome, per hour:

```kusto
AppMetrics
| where Name == "gateway.emails"
| summarize emails = sum(Sum) by outcome = tostring(Properties["outcome"]), bin(TimeGenerated, 1h)
```

Every `451`, with its cause and trace (the same as the `cmg-gateway-451` alert):

```kusto
AppRequests
| where AppRoleName == "cmg-gateway" and Name == "check email"
| where tostring(Properties["gateway.reply_code"]) == "451"
| project TimeGenerated, cause = tostring(Properties["gateway.error_type"]),
          check_id = tostring(Properties["gateway.check_id"]), OperationId
```

Audit records not written, for a checked email or a reviewer's decision (the same as the `cmg-audit-write-failed` alert):

```kusto
union
  (AppDependencies | where Name == "audit write" and Success == false | project TimeGenerated, AppRoleName, OperationId),
  (AppTraces | where Message has "audit record not written for hold" | project TimeGenerated, AppRoleName, OperationId)
```

Model latency, median and p95, per hour (from the spans, which keep every call's duration):

```kusto
AppDependencies
| where Name startswith "decide "
| summarize p50 = percentile(DurationMs, 50), p95 = percentile(DurationMs, 95), calls = count(),
            errors = countif(Success == false) by bin(TimeGenerated, 1h)
```

Held mail waiting, by queue, now:

```kusto
AppMetrics
| where Name == "gateway.holds.pending"
| summarize arg_max(TimeGenerated, Max) by queue = tostring(Properties["queue"])
```

The approved set older than its limit (300 s by default), and events the CRM never got:

```kusto
AppMetrics
| where (Name == "gateway.approved_set.age" and Max > 300)
     or (Name == "gateway.events" and tostring(Properties["result"]) == "dropped")
| project TimeGenerated, Name, Max, Sum, AppRoleInstance
```

Everything about one email, from its check ID:

```kusto
let op = toscalar(AppRequests | where Properties["gateway.check_id"] == "<check id>" | project OperationId | take 1);
union AppRequests, AppDependencies, AppTraces
| where OperationId == op
| project TimeGenerated, Type, Name, Message, DurationMs, Success, Properties
| order by TimeGenerated asc
```

## Alerts

The two log alerts in [`infra/modules/alerts.bicep`](../infra/modules/alerts.bicep) read `ContainerAppConsoleLogs`, not Application Insights. The console log is written for every email whatever `TELEMETRY_SAMPLING` is, and does not depend on an export that could fail, so an alert on it can't go quiet because telemetry did. The two queries above that match them are for looking into an alert, with the trace one click away. `tests/test_alert_queries.py` fails if a log line an alert looks for changes.
