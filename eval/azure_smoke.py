"""Smoke test of a deployed gateway, run from inside its Container Apps environment.

    python eval/azure_smoke.py <gateway-host>

Sends four synthetic messages over SMTP on port 25 with STARTTLS and prints
what the gateway answered, one line each:

- a message without the tenant header: expect 550, not accepted for this organisation
- a clean message: expect 250 (sent) or 451 (the return leg to Exchange isn't set up yet)
- an edited approved claim: expect 550 with what, why and fix
- an offer of value: expect 250, held, and a row in the hold table

Tenant ID comes from ALLOWED_TENANT_ID, as Exchange would stamp it. With
SMOKE_TLS_NAME set, it first checks that STARTTLS presents a certificate for
that name with a chain that verifies against public roots.
"""
from __future__ import annotations

import json
import os
import smtplib
import ssl
import sys
import time
from email.message import EmailMessage


def msg(body: str, tenant: str | None) -> EmailMessage:
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = "rep@fernhill.example", "dr.moss@clinic.example", "Smoke test"
    if tenant:
        m["X-MS-Exchange-CrossTenant-Id"] = tenant
    m.set_content(body)
    return m


def send(host: str, m: EmailMessage) -> tuple[int, str, float]:
    ctx = ssl.create_default_context()
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE   # self-signed until a CA certificate is imported
    t0 = time.monotonic()
    with smtplib.SMTP(host, 25, timeout=60) as s:
        s.ehlo()
        tls = s.has_extn("starttls")
        if tls:
            s.starttls(context=ctx)
            s.ehlo()
        s.mail(m["From"])
        s.rcpt(m["To"])
        try:
            code, resp = s.data(m.as_bytes())
            text = resp.decode()
        except smtplib.SMTPDataError as e:
            code, text = e.smtp_code, e.smtp_error.decode()
    return code, f"{'TLS' if tls else 'no TLS'}: {text}", round((time.monotonic() - t0) * 1000)


def tls_check(host: str, name: str) -> dict:
    """STARTTLS with full verification against public roots, for `name`.

    The roots come from certifi and hold no intermediates, so a verified
    handshake means the gateway sent the whole chain and the name matched."""
    import certifi
    ctx = ssl.create_default_context(cafile=certifi.where())
    with smtplib.SMTP(host, 25, timeout=60) as s:
        s.ehlo()
        s._host = name   # verify the certificate's name, not the host we dialled
        s.starttls(context=ctx)
        c = s.sock.getpeercert()
        return {"verified_for": name, "tls": s.sock.version(),
                "subject": dict(x[0] for x in c["subject"]), "issuer": dict(x[0] for x in c["issuer"]),
                "not_after": c["notAfter"], "san": [v for k, v in c.get("subjectAltName", ())]}


def main() -> None:
    host = sys.argv[1]
    name = os.environ.get("SMOKE_TLS_NAME")
    if name:
        try:
            print("SMOKE " + json.dumps({"case": "certificate", **tls_check(host, name)}))
        except Exception as e:
            print("SMOKE " + json.dumps({"case": "certificate", "error": f"{type(e).__name__}: {e}"}))
    tenant = os.environ.get("ALLOWED_TENANT_ID", "")
    cases = [
        ("no tenant header", msg("Thursday at 3 works for me.", None)),
        ("clean", msg("Hi Dr. Moss,\nThursday at 3 still works for me.\nSam", tenant)),
        ("edited claim", msg("Hi Dr. Moss,\nProduct A is approved for most adults with plaque psoriasis who are "
                             "candidates for systemic therapy.\nSam", tenant)),
        ("offer of value", msg("Hi Dr. Moss,\nWould you and your partner like to join me for dinner on Friday? "
                               "My treat.\nSam", tenant)),
    ]
    for name, m in cases:
        try:
            code, text, ms = send(host, m)
        except Exception as e:  # report and go on
            code, text, ms = 0, f"{type(e).__name__}: {e}", 0
        print("SMOKE " + json.dumps({"case": name, "code": code, "reply": text, "ms": ms}))
    if os.environ.get("HOLD_STORE") == "azure":
        from gateway.holds import store_from_env
        for h in store_from_env().pending():
            print("SMOKE " + json.dumps({"hold": h.id, "queue": h.queue, "bytes": len(h.content),
                                         "route": h.record.get("route")}))


if __name__ == "__main__":
    main()
