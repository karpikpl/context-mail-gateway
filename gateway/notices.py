"""Branded notice to the rep when an email is returned.

In `notice` mode (RETURN_MODE=notice, the default) a returned email is not
refused with 550. The gateway stores the original and a pending notice in
durable storage, then answers 250: the original is never delivered, and the
rep gets one plain email from a compliance mailbox ("Your email was not
sent") with what was flagged, why, how to fix it, and the original attached.
If the write fails, the gateway answers 451 and Exchange retries.

A worker in the gateway sends pending notices, from NOTICE_FROM to the rep,
one of two ways (NOTICE_TRANSPORT):

- smtp (default): over the gateway's return leg, the relay to Exchange on 25
  with STARTTLS and the gateway's certificate, the path approved mail takes.
  No extra permission.
- graph: Microsoft Graph `sendMail` as the NOTICE_FROM mailbox, with the
  managed identity, which leaves a copy in that mailbox's Sent Items. Exchange
  RBAC for Applications scopes `Application Mail.Send` to that one mailbox.
  Until that permission exists the gateway falls back to `ndr` (550 with the
  reason) and logs why; mail is never failed for it.

Delivery is at least once. If the gateway stops between the relay or Graph
accepting a notice and marking it sent, the notice is sent again after the
lease runs out.
"""
from __future__ import annotations

import base64
import html
import json
import logging
import os
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Protocol

from checker.explain import full_sentence
from gateway import telemetry
from gateway.files import write_atomically

log = logging.getLogger("gateway.notices")

# Graph limits a sendMail request to 4 MB. Above this the original is not
# attached; the notice says so and gives the reference instead.
MAX_ATTACHMENT = 3 * 1024 * 1024
LEASE_SECONDS = 120
GIVE_UP_SECONDS = 24 * 3600


class NoticeWriteError(Exception):
    """The notice could not be stored. The gateway answers 451."""


class NoticeSendError(Exception):
    """Graph didn't accept the notice. `permanent` means the permission is missing."""

    def __init__(self, msg: str, permanent: bool = False, blocked_code: int | None = None):
        super().__init__(msg)
        self.permanent = permanent          # the Graph permission is missing
        self.blocked_code = blocked_code    # the relay refused it with a 5xx


@dataclass
class Notice:
    id: str
    kind: str                      # "returned" or "held"
    mail_from: str
    rcpt_tos: list[str]
    content: bytes                 # the original message
    record: dict                   # check id, reasons (flagged, why, fix), pack
    created: float = field(default_factory=time.time)
    state: str = "pending"         # pending, sent, failed
    attempts: int = 0
    next_attempt: float = 0.0
    lease_until: float = 0.0
    last_error: str = ""

    def meta(self) -> dict:
        d = asdict(self)
        d.pop("content")
        return d


def backoff(attempts: int) -> float:
    """30 s, 60 s, 2 min ... capped at one hour."""
    return min(30.0 * 2 ** max(attempts - 1, 0), 3600.0)


class NoticeStore(Protocol):
    def put(self, kind: str, mail_from: str, rcpt_tos: list[str], content: bytes, record: dict) -> Notice: ...
    def due(self, now: float) -> list[Notice]: ...
    def lease(self, n: Notice, now: float) -> bool: ...
    def save(self, n: Notice) -> None: ...


class MemoryNoticeStore:
    def __init__(self) -> None:
        self.items: dict[str, Notice] = {}
        self._lock = threading.Lock()

    def put(self, kind: str, mail_from: str, rcpt_tos: list[str], content: bytes, record: dict) -> Notice:
        n = Notice(str(uuid.uuid4()), kind, mail_from, list(rcpt_tos), content, record)
        self.items[n.id] = n
        return n

    def due(self, now: float) -> list[Notice]:
        return [n for n in self.items.values()
                if n.state == "pending" and n.next_attempt <= now and n.lease_until <= now]

    def lease(self, n: Notice, now: float) -> bool:
        with self._lock:
            cur = self.items[n.id]
            if cur.lease_until > now or cur.state != "pending":
                return False
            cur.lease_until = n.lease_until = now + LEASE_SECONDS
            return True

    def save(self, n: Notice) -> None:
        self.items[n.id] = n


class FileNoticeStore:
    """<root>/<id>/message.eml and meta.json, fsynced; meta.json marks it stored.
    Leases are not shared across processes: one gateway per folder."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._mem = MemoryNoticeStore()

    def put(self, kind: str, mail_from: str, rcpt_tos: list[str], content: bytes, record: dict) -> Notice:
        n = Notice(str(uuid.uuid4()), kind, mail_from, list(rcpt_tos), content, record)
        try:
            d = self.root / n.id
            d.mkdir()
            write_atomically(d / "message.eml", content)
            write_atomically(d / "meta.json", json.dumps(n.meta()).encode())
        except OSError as e:
            raise NoticeWriteError(str(e)) from e
        return n

    def get(self, nid: str) -> Notice:
        d = self.root / nid
        return Notice(content=(d / "message.eml").read_bytes(), **json.loads((d / "meta.json").read_text()))

    def due(self, now: float) -> list[Notice]:
        out = []
        for m in sorted(self.root.glob("*/meta.json")):
            n = self.get(m.parent.name)
            if n.state == "pending" and n.next_attempt <= now and n.lease_until <= now:
                out.append(n)
        return out

    def lease(self, n: Notice, now: float) -> bool:
        cur = self.get(n.id)
        if cur.lease_until > now or cur.state != "pending":
            return False
        n.lease_until = now + LEASE_SECONDS
        self.save(n)
        return True

    def save(self, n: Notice) -> None:
        write_atomically(self.root / n.id / "meta.json", json.dumps(n.meta()).encode())


class AzureNoticeStore:
    """Same storage account, container and table as the holds: the original in
    blob `notices/<id>.eml`, state in table rows with PartitionKey `notice`.
    The blob is written first; the row marks the notice as stored. A lease is
    an ETag-conditional update of `lease_until`, so two replicas never send the
    same notice at the same time."""

    def __init__(self, account_url: str, table_url: str | None = None, credential=None,
                 container=None, table=None, name: str = "holds") -> None:
        if container is None or table is None:
            from azure.data.tables import TableServiceClient
            from azure.identity import DefaultAzureCredential
            from azure.storage.blob import BlobServiceClient
            credential = credential or DefaultAzureCredential()
            table_url = table_url or account_url.replace(".blob.", ".table.")
            container = BlobServiceClient(account_url, credential=credential).get_container_client(name)
            table = TableServiceClient(table_url, credential=credential).get_table_client(name)
        self.container, self.table = container, table

    @staticmethod
    def _entity(n: Notice) -> dict:
        return {"PartitionKey": "notice", "RowKey": n.id, "kind": n.kind, "mail_from": n.mail_from,
                "rcpt_tos": json.dumps(n.rcpt_tos), "record": json.dumps(n.record), "created": n.created,
                "state": n.state, "attempts": n.attempts, "next_attempt": n.next_attempt,
                "lease_until": n.lease_until, "last_error": n.last_error}

    def put(self, kind: str, mail_from: str, rcpt_tos: list[str], content: bytes, record: dict) -> Notice:
        n = Notice(str(uuid.uuid4()), kind, mail_from, list(rcpt_tos), content, record)
        try:
            self.container.upload_blob(f"notices/{n.id}.eml", content, overwrite=False)
            self.table.create_entity(self._entity(n))
        except Exception as e:  # any SDK error means 451
            raise NoticeWriteError(f"{type(e).__name__}: {e}") from e
        return n

    def _from(self, e) -> Notice:
        content = self.container.download_blob(f"notices/{e['RowKey']}.eml").readall()
        n = Notice(e["RowKey"], e["kind"], e["mail_from"], json.loads(e["rcpt_tos"]), content,
                   json.loads(e["record"]), float(e["created"]), e["state"], int(e["attempts"]),
                   float(e["next_attempt"]), float(e["lease_until"]), e.get("last_error", ""))
        n._etag = e.metadata.get("etag") if hasattr(e, "metadata") else None  # type: ignore[attr-defined]
        return n

    def due(self, now: float) -> list[Notice]:
        rows = self.table.query_entities("PartitionKey eq 'notice' and state eq 'pending'")
        return [self._from(e) for e in rows if float(e["next_attempt"]) <= now and float(e["lease_until"]) <= now]

    def lease(self, n: Notice, now: float) -> bool:
        from azure.core import MatchConditions
        from azure.core.exceptions import HttpResponseError
        from azure.data.tables import UpdateMode
        n.lease_until = now + LEASE_SECONDS
        try:
            self.table.update_entity({"PartitionKey": "notice", "RowKey": n.id, "lease_until": n.lease_until},
                                     mode=UpdateMode.MERGE, etag=getattr(n, "_etag", None),
                                     match_condition=MatchConditions.IfNotModified)
        except HttpResponseError:
            return False   # another replica took it
        return True

    def save(self, n: Notice) -> None:
        self.table.upsert_entity(self._entity(n))


def notice_store_from_env():
    kind = os.environ.get("HOLD_STORE", "memory")
    if kind == "azure":
        return AzureNoticeStore(os.environ["HOLD_BLOB_URL"], os.environ.get("HOLD_TABLE_URL"))
    if kind == "file":
        return FileNoticeStore(Path(os.environ.get("HOLD_DIR", "./holds")) / "_notices")
    return MemoryNoticeStore()


# ------------------------------------------------------------------ the email

DEFAULT_TEMPLATE = {
    "company": "Compliance",
    "brand_colour": "#1f4e5f",
    "accent_colour": "#8a3b12",
    "library_url": "",
    "library_label": "Open the approved content library",
    "case_url": "",
    "case_label": "Open the case",
    # Returned notices only: where the rep asks for a review of this email, such as the email in a CRM that reads
    # the gateway's events (docs/events.md). {message_id} is the email's Message-ID, URL-encoded; {ref} the reference.
    "review_url": "",
    "review_label": "Ask for a review",
    "next_step": "Change the email as described, then send it again.",
    "held_next_step": "No action is needed. A reviewer will release it or contact you.",
    "footer": "This notice was sent by the compliance check. Reply to this mailbox with questions.",
    # Used when no reviewer was involved (an automatic return, or a hold); falls back to footer.
    "footer_automatic": "",
    "notify_on_hold": False,
}


def template(pack: dict) -> dict:
    return {**DEFAULT_TEMPLATE, **(pack.get("notice") or {})}


def _fill(url: str, ref: str) -> str:
    return url.replace("{ref}", ref) if url else ""


def render(n: Notice, pack: dict) -> tuple[str, str, str]:
    """(subject, HTML, plain text). Addresses in it: the rep's own recipients only."""
    t = template(pack)
    ref = n.record.get("check_id", n.id)[:8]
    # A check's notice carries at most three findings; a reviewer's return carries every one.
    findings = [{k: full_sentence(v) for k, v in f.items()} for f in n.record.get("findings", [])]
    attached = len(n.content) <= MAX_ATTACHMENT
    held = n.kind == "held"
    subject = "Your email is waiting for review" if held else "Your email was not sent"
    note = (n.record.get("reviewer_note") or "").strip()
    if not note and t.get("footer_automatic"):
        t = {**t, "footer": t["footer_automatic"]}
    confirmed = bool(n.record.get("appeal_confirmed")) and bool(note)
    if held:
        lead = "The compliance check is holding it for a reviewer before it goes out."
    elif confirmed:
        # The answer to the rep's own request is the lead; it isn't repeated as a reviewer's note.
        lead = f"You asked for a review. The compliance officer confirmed the return: {full_sentence(note)}"
        note = ""
    elif note:
        lead = "A compliance reviewer returned it to you. Nobody else received it."
    else:
        lead = "The compliance check returned it to you. Nobody else received it."
    to = ", ".join(n.rcpt_tos)
    attach_line = ("Your original email is attached." if attached
                   else f"Your original email is too large to attach. Quote reference {ref} to get a copy.")
    next_step = t["held_next_step"] if held else t["next_step"]
    links = [(t["library_label"], t["library_url"]), (t["case_label"], _fill(t["case_url"], ref))]
    if not held and not confirmed and t.get("review_url") and n.record.get("message_id"):
        from urllib.parse import quote
        links.append((t["review_label"], _fill(t["review_url"], ref).replace(
            "{message_id}", quote(str(n.record["message_id"]).strip(), safe=""))))
    links = [(label, url) for label, url in links if url]

    lines = [lead, "", f"Addressed to: {to}", ""]
    if note:
        lines += ["Reviewer's note", f"  {note}", ""]
    for i, f in enumerate(findings, 1):
        head = f"Finding {i}" if len(findings) > 1 else "Finding"
        lines += [head, f"  Flagged: {f.get('flagged', '')}"]
        if f.get("why"):
            lines.append(f"  Why: {f['why']}")
        if f.get("fix") and not held:
            lines.append(f"  Fix: {f['fix']}")
        lines.append("")
    if not held:
        lines += [attach_line, ""]
    lines += ["Next step", f"  {next_step}", ""]
    lines += [f"{label}: {url}" for label, url in links]
    lines += ["", f"Reference: {ref}", "", t["footer"]]
    text = "\n".join(lines).strip() + "\n"

    e = html.escape
    brand, accent = t["brand_colour"], t["accent_colour"]
    rows = []
    for f in findings:
        parts = [("Flagged", f.get("flagged", "")), ("Why", f.get("why", ""))]
        if not held:
            parts.append(("Fix", f.get("fix", "")))
        cells = "".join(
            f'<tr><th scope="row" style="text-align:left;vertical-align:top;padding:4px 16px 4px 0;'
            f'width:72px;font-weight:600">{k}</th><td style="padding:4px 0">{e(v)}</td></tr>'
            for k, v in parts if v)
        rows.append(f'<table role="presentation" style="border-collapse:collapse;margin:0 0 14px;'
                    f'border-left:4px solid {accent};padding-left:12px;width:100%">'
                    f'<tr><td style="padding:0 0 0 12px"><table role="presentation" '
                    f'style="border-collapse:collapse">{cells}</table></td></tr></table>')
    link_html = "".join(
        f'<p style="margin:0 0 8px"><a href="{e(url)}" style="color:{brand};font-weight:600;'
        f'text-decoration:underline">{e(label)}</a></p>' for label, url in links)
    body = f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width"><title>{e(subject)}</title></head>
<body style="margin:0;padding:24px 12px;background:#f3f4f4">
<table role="presentation" cellpadding="0" cellspacing="0" width="100%" style="max-width:600px;margin:0 auto;background:#ffffff;border:1px solid #d6dadb">
<tr><td style="padding:20px 28px;background:{brand};font-family:Segoe UI,Arial,sans-serif;font-size:20px;font-weight:600;color:#ffffff">{e(t['company'])}</td></tr>
<tr><td style="padding:28px;font-family:Segoe UI,Arial,sans-serif;font-size:16px;line-height:1.5;color:#1d2425">
<h1 style="margin:0 0 12px;font-size:24px;line-height:1.25;color:#1d2425">{e(subject)}</h1>
<p style="margin:0 0 16px">{e(lead)}</p>
<p style="margin:0 0 20px"><strong>Addressed to:</strong> {e(to)}</p>
{f'<h2 style="margin:0 0 6px;font-size:17px">Reviewer&#39;s note</h2><p style="margin:0 0 20px">{e(note)}</p>' if note else ''}
{''.join(rows)}
{'' if held else f'<p style="margin:6px 0 20px">{e(attach_line)}</p>'}
<h2 style="margin:0 0 6px;font-size:17px">Next step</h2>
<p style="margin:0 0 16px">{e(next_step)}</p>
{link_html}
<p style="margin:18px 0 0;font-size:14px;color:#4b5557">Reference: {e(ref)}</p>
</td></tr>
<tr><td style="padding:16px 28px;border-top:1px solid #d6dadb;font-family:Segoe UI,Arial,sans-serif;font-size:13px;color:#4b5557">{e(t['footer'])}</td></tr>
</table></body></html>"""
    return subject, body, text


def mime_message(n: Notice, pack: dict, mailbox: str) -> bytes:
    """The notice as MIME: plain text and HTML as alternatives, the original
    attached as message/rfc822. Graph sendMail takes this as is (MIME format),
    so what the samples show is what is sent."""
    from email.message import EmailMessage
    subject, body, text = render(n, pack)
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = mailbox, n.mail_from, subject
    m["X-Compliance-Notice"] = f"ref={n.record.get('check_id', n.id)[:8]}"
    m.set_content(text)
    m.add_alternative(body, subtype="html")
    if len(n.content) <= MAX_ATTACHMENT:
        # message/rfc822 must not be base64 encoded (RFC 2046), so the original
        # goes in as a message part. Parsed with compat32, its headers and body
        # are written back as received.
        from email import message_from_bytes
        from email import policy as _p
        m.add_attachment(message_from_bytes(n.content, policy=_p.compat32), filename="Original email.eml")
    return m.as_bytes(policy=m.policy.clone(linesep="\r\n"))   # CRLF, as on the wire


# ------------------------------------------------------------------ sending

class GraphSender:
    """POST /users/{mailbox}/sendMail with the app's managed identity."""

    URL = "https://graph.microsoft.com/v1.0/users/{mailbox}/sendMail"

    def __init__(self, mailbox: str, credential=None, timeout: float = 20.0):
        self.mailbox, self.timeout = mailbox, timeout
        self._credential = credential

    def _token(self) -> str:
        if self._credential is None:
            from azure.identity import DefaultAzureCredential
            self._credential = DefaultAzureCredential()
        return self._credential.get_token("https://graph.microsoft.com/.default").token

    def _post(self, payload: dict | None = None, mime: bytes | None = None):
        import requests
        headers = {"Authorization": f"Bearer {self._token()}"}
        if mime is not None:
            headers["Content-Type"] = "text/plain"
            return requests.post(self.URL.format(mailbox=self.mailbox), data=base64.b64encode(mime),
                                 timeout=self.timeout, headers=headers)
        return requests.post(self.URL.format(mailbox=self.mailbox), json=payload, timeout=self.timeout,
                             headers=headers)

    def send(self, mime: bytes, to: str) -> None:
        try:
            r = self._post(mime=mime)
        except Exception as e:  # network or credential
            raise NoticeSendError(f"{type(e).__name__}: {e}") from e
        if r.status_code == 202:
            return
        raise NoticeSendError(f"HTTP {r.status_code}: {r.text[:200]}", permanent=r.status_code in (401, 403))

    def probe(self) -> tuple[bool, str]:
        """Is the identity allowed to send as the mailbox? Sends a message with no
        recipients: Graph checks the permission first (403 if it is missing) and
        then refuses the empty message (400). Nothing is sent either way."""
        try:
            r = self._post({"message": {"subject": "permission probe", "toRecipients": []},
                            "saveToSentItems": False})
        except Exception as e:
            return False, f"{type(e).__name__}"
        if r.status_code in (400, 202):
            return True, f"HTTP {r.status_code}"
        return False, f"HTTP {r.status_code}: {r.text[:160]}"


class SmtpSender:
    """Through the gateway's own relay to Exchange: from NOTICE_FROM to the rep."""

    def __init__(self, delivery, from_addr: str):
        self.delivery, self.mailbox = delivery, from_addr

    def probe(self) -> tuple[bool, str]:
        return True, "smtp relay"

    def send(self, mime: bytes, to: str) -> None:
        from .delivery import DeliveryError
        try:
            self.delivery.deliver(self.mailbox, [to], mime)
        except DeliveryError as e:
            # A 5xx (for example an IP blocklist while Exchange doesn't recognise
            # the gateway's connector) can be lifted, so it is retried too, but
            # logged as blocked.
            raise NoticeSendError(str(e), blocked_code=e.code if e.permanent else None) from e

    @property
    def last_reply(self) -> str:
        return getattr(self.delivery, "last_reply", "")


class NoticeService:
    """Decides the return mode and runs the worker."""

    def __init__(self, store, sender, pack: dict, mode: str = "notice", probe_every: float = 300.0):
        self.store, self.sender, self.pack = store, sender, pack
        self.mode = mode
        self.ready = False
        self.reason = "not probed yet"
        self.probe_every = probe_every
        self._probed = 0.0

    @property
    def active(self) -> bool:
        """True when a return should become a notice; False means answer 550.
        Reads the last probe; the worker thread probes, never the SMTP session."""
        return self.mode == "notice" and self.sender is not None and self.ready

    def check_permission(self) -> None:
        self._probed = time.time()
        ok, why = self.sender.probe()
        if ok != self.ready or why != self.reason:
            (log.info if ok else log.warning)(
                "notice mailbox %s: %s (%s)", "ready" if ok else "not ready, returning by NDR",
                getattr(self.sender, "mailbox", ""), why)
        self.ready, self.reason = ok, why

    @property
    def notify_on_hold(self) -> bool:
        return bool(template(self.pack)["notify_on_hold"])

    def run_once(self, now: float | None = None) -> int:
        """Send what is due. Returns how many were sent."""
        now = time.time() if now is None else now
        sent = 0
        for n in self.store.due(now):
            if not self.store.lease(n, now):
                continue
            try:
                self.sender.send(mime_message(n, self.pack, getattr(self.sender, "mailbox", "")), n.mail_from)
            except NoticeSendError as e:
                n.attempts += 1
                n.last_error = str(e)[:300]
                n.lease_until = 0.0
                if e.permanent:
                    self.ready = False
                    self.reason = n.last_error
                failed = now - n.created > GIVE_UP_SECONDS
                telemetry.count("gateway.notices", kind=n.kind, result="failed" if failed else "retry")
                if failed:
                    n.state = "failed"
                    log.error("notice %s failed after %d attempts: %s", n.id, n.attempts, n.last_error)
                else:
                    n.next_attempt = now + backoff(n.attempts)
                    if e.blocked_code:
                        n.last_error = f"blocked {e.blocked_code}: {n.last_error}"[:300]
                        log.warning("notice %s blocked by the relay with %d (attempt %d), retrying: %s",
                                    n.id, e.blocked_code, n.attempts, e)
                    else:
                        log.warning("notice %s not sent (attempt %d): %s", n.id, n.attempts, n.last_error)
                self.store.save(n)
                continue
            n.state, n.lease_until = "sent", 0.0
            n.attempts += 1
            self.store.save(n)
            sent += 1
            telemetry.count("gateway.notices", kind=n.kind, result="sent")
            log.info("notice %s for check %s sent %s", n.id, n.record.get("check_id", "")[:8],
                     getattr(self.sender, "last_reply", "") or "")
        return sent

    def start(self, every: float = 10.0) -> None:
        def loop():
            while True:
                try:
                    if time.time() - self._probed > self.probe_every:
                        self.check_permission()
                    self.run_once()
                except Exception as e:  # storage unreachable: try again next round
                    log.warning("notice worker: %s", type(e).__name__)
                time.sleep(every)
        threading.Thread(target=loop, daemon=True, name="notices").start()


def service_from_env(pack: dict, delivery=None) -> NoticeService | None:
    mode = os.environ.get("RETURN_MODE", "notice").lower()
    transport = os.environ.get("NOTICE_TRANSPORT", "smtp").lower()
    from_addr = (os.environ.get("NOTICE_FROM") or os.environ.get("NOTICE_MAILBOX") or "").strip()
    if mode == "ndr":
        return None
    if mode != "notice":
        raise SystemExit(f"RETURN_MODE must be notice or ndr, not {mode!r}")
    if not from_addr:
        log.warning("RETURN_MODE=notice but NOTICE_FROM is not set; returning by NDR")
        return None
    if transport == "graph":
        sender = GraphSender(from_addr)
    elif transport == "smtp":
        if delivery is None:
            log.warning("NOTICE_TRANSPORT=smtp needs the relay; returning by NDR")
            return None
        sender = SmtpSender(delivery, from_addr)
    else:
        raise SystemExit(f"NOTICE_TRANSPORT must be smtp or graph, not {transport!r}")
    return NoticeService(notice_store_from_env(), sender, pack,
                         probe_every=float(os.environ.get("NOTICE_PROBE_SECONDS", "300")))
