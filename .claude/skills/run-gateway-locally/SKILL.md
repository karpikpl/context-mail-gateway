---
name: run-gateway-locally
description: "Start the context-mail-gateway SMTP gateway and its officer API on this machine in mock mode (no Azure, no Exchange) and send test emails through it. Use when asked to run, try, demo or smoke-test the gateway locally, or as the first step before explaining a decision or reviewing held mail."
---

# Run the gateway locally

Everything here runs offline. `MODEL=mock` is a cue list, not a model: use it to test plumbing, never to judge accuracy.

## Steps

1. Install and check.

   ```bash
   uv sync
   uv run pytest -q
   ```

2. Pick a scratch folder outside the repo for held mail and audit records, then start the gateway. Holds and audit records go to files so the officer API (a second process) can read them.

   ```bash
   export CMG_RUN=$(mktemp -d)
   export MODEL=mock TLS_MODE=off DELIVERY=mock \
          HOLD_STORE=file HOLD_DIR=$CMG_RUN/holds \
          AUDIT_STORE=file AUDIT_DIR=$CMG_RUN/audit
   uv run python -m gateway > $CMG_RUN/gateway.log 2>&1 &
   ```

   It listens for SMTP on port 2525 (`LISTEN_PORT` changes it).

3. Start the officer API in a second process with the same settings.

   ```bash
   OFFICER_API_AUTH=off uv run python -m gateway.officer > $CMG_RUN/officer.log 2>&1 &
   ```

   It listens for HTTP on port 8080 (`OFFICER_API_PORT` changes it).

4. Send three emails: one that is sent, one that is held, one that is returned.

   ```bash
   uv run python - <<'PY'
   import smtplib
   from email.message import EmailMessage
   from email.utils import make_msgid

   def send(subject, body):
       m = EmailMessage()
       m["From"], m["To"] = "nadia.okafor@fernhill.example", "dr.moss@clinic.example"
       m["Subject"], m["Message-ID"] = subject, make_msgid(domain="fernhill.example")
       m.set_content(body)
       with smtplib.SMTP("127.0.0.1", 2525) as s:
           try:
               s.send_message(m)
               print(subject, "-> 250", m["Message-ID"])
           except smtplib.SMTPException as e:
               print(subject, "->", e)

   send("Thursday visit", "Hello Dr. Moss, can I come by on Thursday at 2 to drop off the prescribing information?")
   send("Dinner next week", "Hello Dr. Moss, I would like to invite you to dinner next week, on us.")
   send("Product A", "Hello Dr. Moss, Product A works well for most patients and is safer than the rest.")
   PY
   ```

5. Stop both processes when done: `kill %1 %2`, or the process IDs you started.

## Check success

- `$CMG_RUN/gateway.log` starts with `listening on 0.0.0.0:2525, STARTTLS off, ... model mock` and has one `check {...}` line per email, with outcomes `send`, `hold` and `return`.
- The third email prints `550, b'5.7.1 Not sent: the compliance check returned this email to you. Flagged: ...`.
- `curl -s localhost:8080/api/holds` lists one pending hold with the subject "Dinner next week".
- `find $CMG_RUN/audit -name '*.json'` shows three `checked` records.

Returns come back as `550` here because no `NOTICE_FROM` is set; the log says so at start. `docker compose up --build` is the other local loop: the gateway plus a catch-all mailbox at http://localhost:8025.

## Never

- Never set `TLS_MODE=off`, `OFFICER_API_AUTH=off` or `MODEL=mock` anywhere but a local test.
- Never point `RELAY_HOST` at a real mail server from a local run, and never send real email through it.
- Never quote mock scores as evidence about the decision model.
