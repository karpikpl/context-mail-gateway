"""One live test of the return notice, run once from inside the gateway's environment.

    python eval/azure_notice_test.py <gateway-host> <rep-address>

Sends ONE synthetic email the check returns (an approved efficacy claim
without its safety statement, pharma pack) straight to the gateway on 25,
from <rep-address> to a recipient at example.org, with the tenant's
cross-tenant header as Exchange would stamp it. Then it waits for the notice
worker and prints the notice's state from the store. The gateway's own log
shows the relay's answer when it sends the notice to <rep-address>.
No loop: one message per run.
"""
from __future__ import annotations

import json
import os
import smtplib
import ssl
import sys
import time
from email.message import EmailMessage


def main() -> None:
    host, rep = sys.argv[1], sys.argv[2]
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = rep, "dr.moss@example.org", "Study summary"
    m["X-MS-Exchange-CrossTenant-Id"] = os.environ["ALLOWED_TENANT_ID"]
    m.set_content("Hi Dr. Moss,\nAs promised, the study summary from Thursday:\n"
                  "In the invented study FX-201, more adults on Product A than on placebo reached clear or "
                  "almost clear skin at week 16.\nSam\n\n(Synthetic test message for the compliance gateway.)")
    ctx = ssl.create_default_context()
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    with smtplib.SMTP(host, 25, timeout=60) as s:
        s.ehlo()
        s.starttls(context=ctx)
        s.ehlo()
        s.mail(rep)
        s.rcpt(m["To"])
        try:
            code, resp = s.data(m.as_bytes())
            text = resp.decode()
        except smtplib.SMTPDataError as e:
            code, text = e.smtp_code, e.smtp_error.decode()
    print("NOTICE_TEST " + json.dumps({"step": "gateway reply", "code": code, "reply": text}), flush=True)
    if code != 250 or "notice" not in text:
        return
    check = text.rsplit("id=", 1)[-1].strip()
    from gateway.notices import notice_store_from_env
    store = notice_store_from_env()
    for _ in range(12):
        time.sleep(10)
        rows = [e for e in store.table.query_entities("PartitionKey eq 'notice'")
                if json.loads(e["record"]).get("check_id") == check]
        if rows and rows[0]["state"] != "pending":
            break
    for e in rows:
        print("NOTICE_TEST " + json.dumps({"step": "notice", "id": e["RowKey"], "state": e["state"],
                                           "attempts": e["attempts"], "last_error": e.get("last_error", "")}))


if __name__ == "__main__":
    main()
