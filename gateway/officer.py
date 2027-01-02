"""Officer API: held mail over HTTPS, for a review screen.

    python -m gateway.officer          # listens on OFFICER_API_PORT (8080)

    GET  /api/holds[?status=pending|all&limit=100]
    GET  /api/holds/{id}
    POST /api/holds/{id}/release      {"note": "...", "officer": "..."}
    POST /api/holds/{id}/return       {"reason": "...", "officer": "..."}
    POST /api/holds/{id}/confirm-return {"reason": "...", "officer": "..."}   an appeal answered no
    POST /api/appeals                 {"message_id": "...", "question": "...", "rep": "..."}   Holds.Appeal
    GET  /api/mine?message_id=<id>[&message_id=<id>...]   the caller's own emails' results   Holds.Appeal
    POST /api/drafts                  {"draft_id": "...", "mime": "<base64>"}   check and register a draft   Drafts.Register
    GET  /api/audit?message_id=<Message-ID>   or   GET /api/audit/{sha256 of the Message-ID}
    GET  /healthz

Contract: docs/officer-api.md. Every call but /healthz needs an Entra access
token for the API's app registration with the app role OFFICER_API_ROLE
(Holds.Review), except POST /api/appeals and GET /api/mine, which need
OFFICER_API_APPEAL_ROLE (Holds.Appeal), and POST /api/drafts, which needs OFFICER_API_DRAFTS_ROLE
(Drafts.Register) in a delegated token whose signed-in user is the draft's sender; a delegated token must also carry the scope OFFICER_API_SCOPE
(Holds.Access). The decision maker is taken from the token: a signed-in user
(delegated token) or an app (app-only token). An `officer` named in the body
by an app is kept as asserted_officer and marked as not authenticated.

Uses the gateway's own settings for the hold store, delivery and notices, so a
release goes back to Exchange the way approved mail does.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import telemetry
from .holds import APPEAL_QUEUE, FLAGGED_QUEUE, AlreadyDecided, Held, NotAppealable, norm_message_id, returned_findings

log = logging.getLogger("gateway.officer")

MAX_BODY = 16 * 1024
MAX_REASON = 1000
HOLD_PATH = re.compile(r"^/api/holds/([0-9a-fA-F-]{36})(?:/(release|return|confirm-return))?$")
MAX_MESSAGE_ID = 998
MAX_MINE = 50   # Message-IDs in one GET /api/mine
# POST /api/drafts carries a whole message (inline images included) in base64.
MAX_DRAFT_BODY = int(os.environ.get("DRAFT_MAX_BYTES", str(4 * 1024 * 1024))) * 4 // 3 + 4096
AUDIT_PATH = re.compile(r"^/api/audit/([0-9a-f]{64})$")
FLAGGED_PATH = re.compile(r"^/api/flagged/([0-9a-fA-F-]{36})(?:/(review))?$")


class AuthError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code = status, code


# ------------------------------------------------------------------ tokens

class EntraTokens:
    """Validates Entra access tokens: RS256 signature from the tenant's keys,
    issuer (v1 or v2 for the one tenant), audience, expiry, then the app role.
    Returns who called, for the decision record."""

    def __init__(self, tenant: str, audiences: list[str], role: str = "Holds.Review", key_for=None,
                 scope: str = "Holds.Access", appeal_role: str = "Holds.Appeal", drafts_role: str = "Drafts.Register"):
        if not tenant or not audiences:
            raise SystemExit("OFFICER_API_TENANT_ID and OFFICER_API_AUDIENCE are required")
        self.tenant, self.audiences, self.role, self.scope = tenant.lower(), audiences, role, scope
        self.appeal_role, self.drafts_role = appeal_role, drafts_role
        self.issuers = {f"https://login.microsoftonline.com/{self.tenant}/v2.0", f"https://sts.windows.net/{self.tenant}/"}
        self._key_for = key_for or self._jwks_key

    def _jwks_key(self, token: str):
        import jwt
        if not hasattr(self, "_jwks"):
            self._jwks = jwt.PyJWKClient(
                f"https://login.microsoftonline.com/{self.tenant}/discovery/v2.0/keys", cache_keys=True, lifespan=3600)
        return self._jwks.get_signing_key_from_jwt(token).key

    def actor(self, authorization: str | None, appeal: bool = False, drafts: bool = False) -> dict:
        """Who called. `appeal`: the call is a rep's appeal, which needs the appeal role, not the reviewer role.
        `drafts`: a draft registration, which needs the drafts role."""
        import jwt
        if not authorization or not authorization.lower().startswith("bearer "):
            raise AuthError(401, "unauthenticated", "A bearer token is required")
        token = authorization.split(" ", 1)[1].strip()
        try:
            claims = jwt.decode(token, self._key_for(token), algorithms=["RS256"], audience=self.audiences,
                                options={"require": ["exp", "iss", "aud", "tid", "oid"]}, leeway=60)
        except Exception as e:
            raise AuthError(401, "unauthenticated", f"The token was not accepted ({type(e).__name__})") from e
        if claims.get("iss") not in self.issuers or str(claims.get("tid", "")).lower() != self.tenant:
            raise AuthError(401, "unauthenticated", "The token is from another tenant")
        roles = claims.get("roles") or []
        scopes = (claims.get("scp") or "").split()
        need = self.drafts_role if drafts else self.appeal_role if appeal else self.role
        if need not in roles:
            raise AuthError(403, "forbidden", f"The caller does not have the {need} role")
        if scopes:   # delegated: a signed-in person, through an app that asked for the scope
            if self.scope not in scopes:
                raise AuthError(403, "forbidden", f"The token was not issued for the {self.scope} scope")
            return {"type": "user", "oid": claims["oid"],
                    "upn": claims.get("preferred_username") or claims.get("upn") or claims.get("unique_name", ""),
                    "name": claims.get("name", ""), "via_app": claims.get("azp") or claims.get("appid", ""),
                    "email": claims.get("email", "")}
        return {"type": "app", "oid": claims["oid"], "app_id": claims.get("azp") or claims.get("appid", "")}


class NoAuth:
    """Local development only."""

    def actor(self, authorization, appeal: bool = False, drafts: bool = False):
        # A local draft's sender is its From address.
        if drafts:
            return {"type": "local", "oid": "local"}
        # A local appeal names its rep in the body, as an app caller does.
        if appeal:
            return {"type": "app", "oid": "local", "app_id": "local"}
        return {"type": "user", "oid": "local", "upn": "local-reviewer", "name": "Local reviewer"}


def actor_label(actor: dict) -> str:
    return actor.get("upn") or actor["oid"] if actor["type"] == "user" else f"app:{actor.get('app_id') or actor['oid']}"


# ------------------------------------------------------------------ views

def _iso(t: float | None) -> str | None:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if t else None


STATUS = {None: "pending", "released": "released", "returned": "returned", "rejected": "rejected",
          "releasing": "in_progress", "returning": "in_progress", "sent": "sent", "reviewed": "reviewed"}


def redacted_subject(content: bytes) -> str:
    """The email's subject with names, addresses, phone numbers and ten-digit
    IDs replaced by tokens, as the hold store keeps the body. Its tokens are
    numbered on their own: [NAME1] here need not be [NAME1] in the body."""
    from email import policy
    from email.parser import BytesHeaderParser

    from checker.redact import redact
    try:
        subject = str(BytesHeaderParser(policy=policy.default).parsebytes(content).get("Subject", "") or "")
    except Exception:
        return ""
    return redact(" ".join(subject.split()))[0]


_PACK: dict | None = None   # the gateway's pack, for plain-language reasons (set at start)


def set_pack(pack: dict | None) -> None:
    global _PACK
    _PACK = pack


def reviewer_reasons(record: dict, pack: dict | None) -> list[dict]:
    """Each finding once, in plain words (checker/explain.py). Two checks that
    found the same thing (the email's type and a flag, say) share one item;
    `rules` lists both, `rule` is the first."""
    from checker.explain import explain
    out: list[dict] = []
    for x in record.get("reasons", []):
        e = explain(x, record, pack)
        same = next((o for o in out if o["title"] == e["title"] and o["route"] == x.get("route")), None)
        block = [x.get("id")] if x.get("source") in ("approved", "withdrawn") and x.get("id") != "required-text" \
            else []
        if same:
            same["rules"].append(x.get("id"))
            same["blocks"] += [b for b in block if b not in same["blocks"]]
            same["detail"] = f"{same['detail']}; {e['detail']}"
            same["soft"] = same["soft"] and bool(x.get("soft"))
            continue
        out.append({"source": x.get("source"), "rule": x.get("id"), "rules": [x.get("id")], "route": x.get("route"),
                    "title": e["title"], "why": e["why"], "fix": e["fix"], "detail": e["detail"], "blocks": block,
                    "flagged": e["title"], "soft": bool(x.get("soft"))})
    return out


def recipients_view(h: Held, headers) -> dict:
    """Who the email goes to if it is released: the To and Cc headers with
    their names, and any envelope recipient the headers don't show (Bcc).
    Callers hold Holds.Review, the role that may release to them."""
    from email.utils import getaddresses

    def people(name: str) -> list[dict]:
        vals = [str(v) for v in (headers.get_all(name) or [])] if headers is not None else []
        return [{"name": n, "address": a} for n, a in getaddresses(vals) if a]

    to, cc = people("To"), people("Cc")
    shown = {x["address"].lower() for x in to + cc}
    other = [{"name": "", "address": a} for a in h.rcpt_tos if a and a.lower() not in shown]
    domains = sorted({a.rsplit("@", 1)[-1].lower() for a in h.rcpt_tos if "@" in a})
    return {"count": len(h.rcpt_tos), "domains": domains, "to": to, "cc": cc, "other": other}


def reviewer_text(h: Held) -> str | None:
    """The email body as the recipient reads it, line and paragraph breaks kept,
    names and identifiers as tokens; derived from the stored original at read
    time, so every hold shows it. None if the original can't be read."""
    from email import policy
    from email.parser import BytesParser

    from checker.extract import readable_text
    from checker.redact import redact
    try:
        return redact(readable_text(BytesParser(policy=policy.default).parsebytes(h.content)))[0]
    except Exception as e:
        log.warning("reviewer text for hold %s not derived: %s", h.id, type(e).__name__)
        return None


def hold_view(h: Held, full: bool = False, pack: dict | None = None) -> dict:
    """What a reviewer sees: the redacted text, the reasons and who it goes to.
    The original is never returned."""
    from email import policy
    from email.parser import BytesHeaderParser
    r = h.record
    try:
        headers = BytesHeaderParser(policy=policy.default).parsebytes(h.content)
    except Exception:
        headers = None
    out = {
        "id": h.id, "status": STATUS.get(h.decision, h.decision), "received": _iso(h.received),
        "route": h.queue, "subject": redacted_subject(h.content),
        "check_id": r.get("check_id"), "message_id": r.get("message_id"),
        "pack": r.get("pack"), "pack_version": r.get("pack_version"), "sender": h.mail_from,
        "recipients": recipients_view(h, headers),
        "reasons": reviewer_reasons(r, pack if pack is not None else _PACK),
        "decision": None,
    }
    if h.decision in ("released", "returned", "rejected"):
        out["decision"] = r.get("decision") or {"action": h.decision, "by": {"label": h.decided_by}}
    if r.get("appeal"):
        out["appeal"] = appeal_view(r["appeal"])
    if full:
        out["redacted_text"] = reviewer_text(h)
        # What the decision model read: one line, subject first, approved text as markers.
        # None when the hold has no stored model text.
        out["model_text"] = r.get("review_text")
        if out["redacted_text"] is None:
            out["redacted_text"] = r.get("review_text")
        if out["redacted_text"] is None:
            out["text_note"] = "The text of this email can't be read from the stored original."
    return out


def flagged_view(h: Held, full: bool = False, pack: dict | None = None) -> dict:
    """A sent email with a flag, as its queue reviews it afterwards: what was flagged and with what
    score, who sent it to whom and when, the link to its audit record, and the review once done."""
    from .audit import message_hash
    out = hold_view(h, full=full, pack=pack)
    out.pop("decision", None)
    r = h.record
    mh = message_hash(r.get("message_id"))
    out.update({"status": "reviewed" if h.decision == "reviewed" else "open", "sent_at": out.pop("received"),
                "flags": r.get("flags") or [], "message_id_sha256": mh,
                "record_url": f"/api/audit/{mh}" if mh else None, "review": None})
    rv = r.get("review") or {}
    if h.decision == "reviewed":
        out["review"] = {"at": rv.get("at"), "by": rv.get("by"), "note": rv.get("note"),
                         "follow_up": rv.get("follow_up")}
    return out


def appeal_view(a: dict) -> dict:
    """The rep's appeal as a reviewer reads it: the question, who asked and when, how the
    email was returned first (by the check, or by a reviewer with a reason) and the outcome."""
    ret = a.get("returned") or {}
    dec = ret.get("decision") or {}
    by = a.get("by") or {}
    return {"question": a.get("question"), "at": _iso(a.get("at")),
            "by": {k: by.get(k) for k in ("type", "oid", "upn", "name", "asserted_rep") if by.get(k)},
            "returned": {"by_check": bool(ret.get("by_check")), "at": dec.get("at"),
                         "by": dec.get("by") or {"label": ret.get("by")}, "reason": dec.get("reason"),
                         "route": ret.get("queue")},
            "outcome": a.get("outcome")}


def mine_view(h: Held, pack: dict | None = None) -> dict:
    """A stored email's result as its sender may read it: what the rep's notice says, and no more.
    No text, no recipients, no reviewer's identity."""
    r = h.record
    appeal = r.get("appeal") or {}
    if h.queue == FLAGGED_QUEUE:
        # Sent; the rep sees a reviewer's follow-up question, never the flag or its score.
        fu = (r.get("review") or {}).get("follow_up")
        return {"message_id": r.get("message_id"), "status": "sent", "id": h.id, "queue": "send",
                "received": _iso(h.received), "decided_at": _iso(h.received), "returned_by": None,
                "reasons": [], "reviewer_note": None, "appeal": None,
                "follow_up": {"question": fu, "at": (r.get("review") or {}).get("at")} if fu else None}
    if h.decision is None:
        status = "appealed" if h.queue == APPEAL_QUEUE else "held"
    elif h.decision in ("releasing", "returning"):
        status = "deciding"
    elif h.decision == "returned" and appeal.get("outcome") == "return_confirmed":
        status = "return_confirmed"
    else:
        status = h.decision
    dec = r.get("decision") or {}
    by_reviewer = h.decision == "returned" and r.get("returned_by") != "check" or bool(appeal)
    held = status in ("held", "deciding")
    try:
        findings = returned_findings(r, pack if pack is not None else _PACK, every=by_reviewer)
    except Exception as e:   # the status still answers; the reasons are in the rep's notice
        log.warning("findings for %s not derived: %s", h.id, type(e).__name__)
        findings = []
    if held:
        findings = [{k: v for k, v in f.items() if k != "fix"} for f in findings]   # as the held notice
    out = {"message_id": r.get("message_id"), "status": status, "id": h.id,
           "queue": (appeal.get("returned") or {}).get("queue") if appeal else h.queue,
           "received": _iso(h.received), "decided_at": dec.get("at") if h.decision else None,
           "returned_by": ("check" if r.get("returned_by") == "check" and not appeal else "reviewer")
           if h.decision == "returned" else None,
           "reasons": findings, "reviewer_note": None, "appeal": None, "follow_up": None}
    if h.decision == "returned" and dec.get("reason"):
        out["reviewer_note"] = dec["reason"]
    if appeal:
        out["appeal"] = {"at": _iso(appeal.get("at")), "outcome": appeal.get("outcome")}
    return out


def _addresses(h: Held) -> set[str]:
    """The sender of a stored email: its envelope sender and its From address."""
    from email import policy
    from email.parser import BytesHeaderParser
    from email.utils import getaddresses
    out = {h.mail_from.strip().lower()} if h.mail_from else set()
    try:
        frm = BytesHeaderParser(policy=policy.default).parsebytes(h.content).get_all("From") or []
        out |= {a.strip().lower() for _, a in getaddresses([str(v) for v in frm]) if a}
    except Exception:   # noqa: S110 (the envelope sender is enough)
        pass
    return out


# ------------------------------------------------------------------ the service

def _is_not_found(e: Exception) -> bool:
    """True when a hold store says "no such hold": KeyError (memory), FileNotFoundError (file) or
    Azure's ResourceNotFoundError. Compared by class name because the Azure packages are optional
    and are not imported in local mode."""
    return type(e).__name__ in ("KeyError", "ResourceNotFoundError", "FileNotFoundError")


class OfficerApi:
    """The operations, without HTTP. Each returns (status, body)."""

    def __init__(self, store, delivery, notices, auth, audit=None, checker=None, drafts=None, events=None):
        self.store, self.delivery, self.notices, self.auth, self.audit = store, delivery, notices, auth, audit
        # Draft registration (gateway/drafts.py): the gateway's checker and the registration store.
        self.checker, self.drafts = checker, drafts
        self.events = events   # events to a CRM (gateway/events.py); None: off

    def _emit(self, h: Held, kind: str) -> None:
        """A decision's event for a CRM: the sender's view of the email after it. Never fails the decision."""
        if self.events is None or h is None:
            return
        try:
            r = h.record
            self.events.emit(self.events.build(
                kind, mine_view(h), h.mail_from, list(h.rcpt_tos or []), check_id=r.get("check_id"),
                outcome=r.get("outcome"), route=r.get("route") or h.queue, flags=r.get("flags"),
                ref=(r.get("registration") or {}).get("ref")))
        except Exception as e:   # noqa: BLE001
            log.warning("event for %s not built: %s", h.id, type(e).__name__)

    def _audit(self, event: str, h: Held, actor: dict, detail: dict) -> dict:
        """Append the reviewer's decision to the audit record. The decision has already happened and
        is on the hold too, so a failed write is logged and reported, not undone."""
        if self.audit is None:
            return {"written": False, "reason": "no audit store configured"}
        from .audit import AuditWriteError, decision_record
        who = {"type": actor.get("type"), "oid": actor.get("oid"), "upn": actor.get("upn"), "name": actor.get("name"),
               "app_id": actor.get("app_id")}
        if detail.get("asserted_officer"):
            who["asserted_officer"] = detail["asserted_officer"]["value"]
        if detail.get("asserted_rep"):
            who["asserted_rep"] = detail["asserted_rep"]["value"]
        try:
            rec = decision_record(event, h, who)
            if event == "flag_reviewed":
                rec.update({"flags": h.record.get("flags") or [], "follow_up": bool(detail.get("follow_up"))})
            self.audit.append(rec)
            return {"written": True}
        except AuditWriteError as e:
            log.error("audit record not written for hold %s (%s): %s", h.id, event, e)
            return {"written": False, "reason": "audit store unavailable"}

    def audit_records(self, key: str | None) -> tuple[int, dict]:
        if self.audit is None:
            return 503, {"error": "store_unavailable", "message": "No audit store configured"}
        if not key:
            return 400, {"error": "bad_request", "message": "message_id is required"}
        return 200, {"message_id_sha256": key, "records": self.audit.find(key)}

    def _get(self, hold_id: str) -> Held | None:
        try:
            return self.store.get(hold_id)
        except Exception as e:
            if _is_not_found(e):
                return None
            raise

    def handle(self, method: str, path: str, authorization: str | None, body: bytes) -> tuple[int, dict]:
        url = urlparse(path)
        if method == "GET" and url.path == "/healthz":
            return self.health()
        appeal = url.path == "/api/appeals"
        own = url.path == "/api/mine"
        if url.path == "/api/drafts":
            return self.draft(method, authorization, body)
        try:
            actor = self.auth.actor(authorization, appeal=True) if appeal or own else self.auth.actor(authorization)
        except AuthError as e:
            return e.status, {"error": e.code, "message": str(e)}
        if own:
            if method != "GET":
                return 405, {"error": "bad_request", "message": "Method not allowed"}
            return self.mine(actor, parse_qs(url.query))
        if appeal:
            if method != "POST":
                return 405, {"error": "bad_request", "message": "Method not allowed"}
            data = _json_object(body)
            if data is None:
                return 400, {"error": "bad_request", "message": "The body must be a JSON object"}
            return self.appeal(actor, data)
        if method == "GET" and url.path == "/api/holds":
            return self.list(actor, parse_qs(url.query))
        if method == "GET" and url.path == "/api/audit":
            from .audit import message_hash
            return self.audit_records(message_hash((parse_qs(url.query).get("message_id") or [""])[0]))
        if method == "GET" and url.path == "/api/flagged":
            return self.flagged(actor, parse_qs(url.query))
        fm = FLAGGED_PATH.match(url.path)
        if fm:
            item_id, action = fm.group(1).lower(), fm.group(2)
            if method == "GET" and action is None:
                return self.flagged_one(actor, item_id)
            if method != "POST" or action is None:
                return 405, {"error": "bad_request", "message": "Method not allowed"}
            data = _json_object(body)
            if data is None:
                return 400, {"error": "bad_request", "message": "The body must be a JSON object"}
            return self.review_flagged(actor, item_id, data)
        am = AUDIT_PATH.match(url.path)
        if method == "GET" and am:
            return self.audit_records(am.group(1))
        m = HOLD_PATH.match(url.path)
        if not m:
            return 404, {"error": "not_found", "message": "No such endpoint"}
        hold_id, action = m.group(1).lower(), m.group(2)
        if method == "GET" and action is None:
            return self.one(actor, hold_id)
        if method != "POST" or action is None:
            return 405, {"error": "bad_request", "message": "Method not allowed"}
        data = _json_object(body)
        if data is None:
            return 400, {"error": "bad_request", "message": "The body must be a JSON object"}
        if action == "release":
            return self.release(actor, hold_id, data)
        return self.return_(actor, hold_id, data, confirm=action == "confirm-return")

    def draft(self, method: str, authorization: str | None, body: bytes) -> tuple[int, dict]:
        """POST /api/drafts: check a draft before it is sent and, if it would be sent, register it.
        Only a signed-in sender registers their own draft; an app-only token is refused."""
        try:
            actor = self.auth.actor(authorization, drafts=True)
        except AuthError as e:
            return e.status, {"error": e.code, "message": str(e)}
        if method != "POST":
            return 405, {"error": "bad_request", "message": "Method not allowed"}
        if actor["type"] == "app":
            return 403, {"error": "forbidden", "message": "A draft is registered on behalf of its signed-in sender"}
        data = _json_object(body)
        if data is None:
            return 400, {"error": "bad_request", "message": "The body must be a JSON object"}
        if self.checker is None:
            return 503, {"error": "not_configured", "message": "Draft registration is off at this gateway (DRAFT_STORE)"}
        from .drafts import register
        caller = self._caller(actor, "") if actor["type"] == "user" else None
        with telemetry.child("draft register") as span:
            status, out = register(self.checker, self.drafts, data, caller, self.audit)
            span.set(check_id=out.get("check_id"), outcome=out.get("outcome"), registered=bool(out.get("ref")),
                     status_code=status)
        telemetry.count("gateway.drafts.registered", outcome=out.get("outcome") or out.get("error"), status_code=status)
        log.info("officer draft %s", json.dumps({"by": actor_label(actor) if actor["type"] != "local" else "local",
                                                 "status": status, "outcome": out.get("outcome"),
                                                 "registered": bool(out.get("ref"))}))
        return status, out

    def health(self) -> tuple[int, dict]:
        try:
            self.store.recent(1)
        except Exception as e:
            return 503, {"error": "store_unavailable", "message": type(e).__name__}
        return 200, {"ok": True}

    def list(self, actor: dict, q: dict[str, list[str]]) -> tuple[int, dict]:
        status = (q.get("status") or ["pending"])[0]
        try:
            limit = max(1, min(int((q.get("limit") or ["100"])[0]), 500))
        except ValueError:
            return 400, {"error": "bad_request", "message": "limit must be a number"}
        if status not in ("pending", "all"):
            return 400, {"error": "bad_request", "message": "status must be pending or all"}
        if status == "pending":
            holds = self.store.pending()[:limit]
        else:
            # A return by the check is kept only so its rep can appeal it: listed once appealed.
            holds = [h for h in self.store.recent(limit) if h.queue != FLAGGED_QUEUE
                     and (h.record.get("returned_by") != "check" or h.record.get("appeal"))]
        log.info("officer list %s", json.dumps({"by": actor_label(actor), "status": status, "count": len(holds)}))
        return 200, {"holds": [hold_view(h) for h in holds]}

    def flagged(self, actor: dict, q: dict[str, list[str]]) -> tuple[int, dict]:
        """GET /api/flagged: sent emails with a flag, newest first. status open (default), reviewed or all."""
        status = (q.get("status") or ["open"])[0]
        try:
            limit = max(1, min(int((q.get("limit") or ["100"])[0]), 500))
        except ValueError:
            return 400, {"error": "bad_request", "message": "limit must be a number"}
        if status not in ("open", "reviewed", "all"):
            return 400, {"error": "bad_request", "message": "status must be open, reviewed or all"}
        want = {"open": {"sent"}, "reviewed": {"reviewed"}, "all": {"sent", "reviewed"}}[status]
        items = [h for h in self.store.recent(100000) if h.queue == FLAGGED_QUEUE and h.decision in want]
        items = sorted(items, key=lambda h: h.received, reverse=True)[:limit]
        log.info("officer flagged %s", json.dumps({"by": actor_label(actor), "status": status, "count": len(items)}))
        return 200, {"flagged": [flagged_view(h) for h in items]}

    def _flagged_item(self, item_id: str) -> Held | None:
        h = self._get(item_id)
        return h if h is not None and h.queue == FLAGGED_QUEUE else None

    def flagged_one(self, actor: dict, item_id: str) -> tuple[int, dict]:
        h = self._flagged_item(item_id)
        if h is None:
            return 404, {"error": "not_found", "message": "No such flagged email"}
        log.info("officer read %s", json.dumps({"by": actor_label(actor), "flagged": item_id}))
        return 200, flagged_view(h, full=True)

    def review_flagged(self, actor: dict, item_id: str, data: dict) -> tuple[int, dict]:
        """POST /api/flagged/<id>/review {note?, follow_up?}: the reviewer has read it. A follow-up
        question is for the rep, who reads it with the email's result (GET /api/mine). Once."""
        note = str(data.get("note") or "").strip()
        follow_up = str(data.get("follow_up") or "").strip()
        if len(note) > MAX_REASON or len(follow_up) > MAX_REASON:
            return 400, {"error": "bad_request", "message": f"note and follow_up are at most {MAX_REASON} characters"}
        if self._flagged_item(item_id) is None:
            return 404, {"error": "not_found", "message": "No such flagged email"}
        detail = self._detail(actor, "review", data, **({"note": note} if note else {}),
                              **({"follow_up": follow_up} if follow_up else {}))
        detail["by"] = {"label": actor_label(actor), **{k: actor.get(k) for k in ("type", "oid", "upn", "name") if actor.get(k)}}
        try:
            h = self.store.review_flagged(item_id, detail)
        except AlreadyDecided as e:
            return 409, {"error": "already_reviewed", "message": "This email has been reviewed already",
                         "flagged": flagged_view(e.held)}
        log.info("officer decision %s", json.dumps({"flagged": item_id, "action": "review", "actor_type": actor["type"],
                                                    "actor": actor_label(actor), "follow_up": bool(follow_up)}))
        self._emit(h, "reviewed")
        return 200, {**flagged_view(h), "audit": self._audit("flag_reviewed", h, actor,
                                                              {"follow_up": bool(follow_up)})}

    def one(self, actor: dict, hold_id: str) -> tuple[int, dict]:
        h = self._get(hold_id)
        if h is None:
            return 404, {"error": "not_found", "message": "No such hold"}
        log.info("officer read %s", json.dumps({"by": actor_label(actor), "hold": hold_id}))
        return 200, hold_view(h, full=True)

    @staticmethod
    def _detail(actor: dict, action: str, data: dict, **extra) -> dict:
        d = {"action": action, "at": _iso(time.time()), "by": actor, **extra}
        if actor["type"] == "app" and str(data.get("officer") or "").strip():
            d["asserted_officer"] = {"value": str(data["officer"]).strip()[:200], "authenticated": False}
        return d

    def release(self, actor: dict, hold_id: str, data: dict) -> tuple[int, dict]:
        if self._get(hold_id) is None:
            return 404, {"error": "not_found", "message": "No such hold"}
        note = str(data.get("note") or "").strip()[:MAX_REASON]
        detail = self._detail(actor, "release", data, **({"note": note} if note else {}))
        from .delivery import DeliveryError
        try:
            with telemetry.child("release", "CLIENT", hold_id=hold_id):
                h = self.store.release(hold_id, actor_label(actor), self.delivery, detail)
        except AlreadyDecided as e:
            return 409, {"error": "already_decided", "message": str(e), "hold": hold_view(e.held)}
        except DeliveryError as e:
            log.warning("officer release %s not delivered: %s", hold_id, e)
            return 502, {"error": "delivery_failed", "message": str(e)[:300],
                         "hold": hold_view(self.store.get(hold_id))}
        log.info("officer decision %s", json.dumps({"hold": hold_id, "action": "release", "actor_type": actor["type"],
                                                    "actor": actor_label(actor),
                                                    "reply": h.record.get("decision", {}).get("delivery", {}).get("reply", "")}))
        self._emit(h, "decided")
        return 200, {**hold_view(h), "audit": self._audit("released", h, actor, detail)}

    def return_(self, actor: dict, hold_id: str, data: dict, confirm: bool = False) -> tuple[int, dict]:
        """Return to the rep with a reason. On an appeal (or with `confirm`, which requires one) this
        confirms the return: the reason is the reviewer's answer to the rep's question."""
        reason = str(data.get("reason") or "").strip()
        if not reason or len(reason) > MAX_REASON:
            return 400, {"error": "reason_required", "message": f"A reason of 1 to {MAX_REASON} characters is required"}
        if self._get(hold_id) is None:
            return 404, {"error": "not_found", "message": "No such hold"}
        if self.notices is None:
            return 503, {"error": "store_unavailable", "message": "No notice store configured"}
        appealed = self.store.get(hold_id).queue == APPEAL_QUEUE
        if confirm and not appealed:
            return 409, {"error": "not_appealed", "message": "Only an appealed email can have its return confirmed",
                         "hold": hold_view(self.store.get(hold_id))}
        action = "confirm_return" if appealed else "return"
        detail = self._detail(actor, action, data, reason=reason)
        try:
            h, n = self.store.return_to_sender(hold_id, actor_label(actor), reason, self.notices, detail,
                                                pack=_PACK)
        except AlreadyDecided as e:
            return 409, {"error": "already_decided", "message": str(e), "hold": hold_view(e.held)}
        log.info("officer decision %s", json.dumps({"hold": hold_id, "action": action, "actor_type": actor["type"],
                                                    "actor": actor_label(actor), "notice": n.id}))
        event = "return_confirmed" if appealed else "returned"
        self._emit(h, "decided")
        return 200, {**hold_view(h), "audit": self._audit(event, h, actor, detail)}

    @staticmethod
    def _caller(actor: dict, asserted: str) -> set[str]:
        """The addresses that count as the caller: a signed-in rep's from the token; an app's
        named in `rep` (not authenticated)."""
        if actor["type"] == "user":
            return {a.strip().lower() for a in (actor.get("upn"), actor.get("email")) if a}
        return {asserted.strip().lower()[:200]} if asserted.strip() else set()

    def mine(self, actor: dict, q: dict[str, list[str]]) -> tuple[int, dict]:
        """The results of the caller's own emails, by Message-ID: held, returned, appealed, released,
        return_confirmed or rejected from the hold store; sent from the audit record. An email the
        caller didn't send, or one the gateway doesn't know, is left out, so a caller learns nothing
        about other people's email."""
        mids = list(dict.fromkeys(m.strip() for m in q.get("message_id") or [] if m.strip()))
        if not mids:
            return 400, {"error": "bad_request", "message": "message_id is required"}
        if len(mids) > MAX_MINE or any(len(m) > MAX_MESSAGE_ID for m in mids):
            return 400, {"error": "bad_request", "message": f"At most {MAX_MINE} Message-IDs of up to {MAX_MESSAGE_ID} characters"}
        caller = self._caller(actor, (q.get("rep") or [""])[0])
        if not caller:
            return 400, {"error": "bad_request", "message": "An app caller names the rep in `rep`"}
        stored = self.store.by_message_ids(mids)
        out = []
        from .audit import address_hash, message_hash
        hashes = {address_hash(a) for a in caller}
        for mid in mids:
            mine = [h for h in stored.get(norm_message_id(mid), []) if _addresses(h) & caller]
            if mine:
                h = next((h for h in reversed(mine) if h.record.get("appeal")), None) or mine[-1]
                out.append({**mine_view(h), "message_id": mid})
                continue
            if self.audit is None:
                continue
            try:
                checked = [r for r in self.audit.find(message_hash(mid)) if r.get("event") in ("checked", "registered_send")
                           and r.get("sender_sha256") in hashes]
            except Exception as e:   # the hold store answered; a missing audit read only leaves sent emails out
                log.warning("audit read for mine failed: %s", type(e).__name__)
                continue
            sent = [r for r in checked if r.get("outcome") == "send"]
            if sent:
                out.append({"message_id": mid, "status": "sent", "id": None, "queue": "send", "received": sent[-1].get("at"),
                            "decided_at": sent[-1].get("at"), "returned_by": None, "reasons": [], "reviewer_note": None,
                            "appeal": None, "follow_up": None})
        log.info("officer mine %s", json.dumps({"by": actor_label(actor), "asked": len(mids), "found": len(out)}))
        return 200, {"emails": out}

    def appeal(self, actor: dict, data: dict) -> tuple[int, dict]:
        """A rep asks for their own returned email to be reviewed: returned -> pending, queue `appeal`.
        The caller must be the email's sender: a signed-in rep by the token's address, an app by `rep`
        in the body (kept as asserted_rep, not authenticated). Anything else is 404, so a caller
        can't learn about other people's email."""
        mid = str(data.get("message_id") or "").strip()
        question = str(data.get("question") or "").strip()
        if not mid or len(mid) > MAX_MESSAGE_ID:
            return 400, {"error": "bad_request", "message": "message_id is required"}
        if not question or len(question) > MAX_REASON:
            return 400, {"error": "question_required", "message": f"A question of 1 to {MAX_REASON} characters is required"}
        if actor["type"] == "user":
            caller = {a.strip().lower() for a in (actor.get("upn"), actor.get("email")) if a}
            rep = {k: actor.get(k) for k in ("type", "oid", "upn", "name") if actor.get(k)}
        else:
            asserted = str(data.get("rep") or "").strip().lower()[:200]
            if not asserted:
                return 400, {"error": "bad_request", "message": "An app caller names the rep in `rep`"}
            caller = {asserted}
            rep = {"type": "app", "oid": actor.get("oid"), "app_id": actor.get("app_id"),
                   "asserted_rep": {"value": asserted, "authenticated": False}}
        mine = [h for h in self.store.by_message_id(mid) if _addresses(h) & caller]
        if not mine:
            log.info("officer appeal %s", json.dumps({"by": actor_label(actor), "found": False}))
            return 404, {"error": "not_found", "message": "No returned email of yours with this Message-ID"}
        target = next((h for h in reversed(mine) if h.record.get("appeal")), None) or \
            next((h for h in reversed(mine) if h.decision == "returned"), None) or mine[-1]
        try:
            h = self.store.appeal(target.id, rep, question)
        except NotAppealable as e:
            return 409, {"error": e.why, "message": {
                "already_appealed": "This email has been appealed already",
                "not_returned": "Only a returned email can be appealed"}.get(e.why, str(e)),
                "id": e.held.id, "status": STATUS.get(e.held.decision, e.held.decision)}
        log.info("officer appeal %s", json.dumps({"hold": h.id, "by": actor_label(actor), "actor_type": actor["type"]}))
        written = self._audit("appealed", h, actor, {"asserted_rep": rep["asserted_rep"]} if "asserted_rep" in rep else {})
        self._emit(h, "appealed")
        return 201, {"id": h.id, "status": "pending", "route": h.queue, "appealed_at": _iso(h.record["appeal"]["at"]),
                     "audit": written}


def _json_object(body: bytes) -> dict | None:
    try:
        data = json.loads(body or b"{}")
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


ROUTES = {"/healthz", "/api/drafts", "/api/mine", "/api/appeals", "/api/holds", "/api/audit", "/api/flagged"}


def route_of(path: str) -> str:
    """The path as a template for telemetry: IDs become {id} or {key}, anything unknown is "other"."""
    if path in ROUTES:
        return path
    m = HOLD_PATH.match(path)
    if m:
        return "/api/holds/{id}" + (f"/{m.group(2)}" if m.group(2) else "")
    m = FLAGGED_PATH.match(path)
    if m:
        return "/api/flagged/{id}" + (f"/{m.group(2)}" if m.group(2) else "")
    if AUDIT_PATH.match(path):
        return "/api/audit/{key}"
    return "other"


def pending_by_queue(store) -> list[tuple[int, dict]]:
    """Held emails waiting for a reviewer, by queue, for the gateway.holds.pending gauge."""
    counts: dict[str, int] = {}
    for h in store.pending():
        counts[h.queue] = counts.get(h.queue, 0) + 1
    return [(n, {"queue": q}) for q, n in sorted(counts.items())]


def make_handler(api: OfficerApi):
    class Handler(BaseHTTPRequestHandler):
        server_version = "officer-api"
        sys_version = ""

        def _run(self, method):
            with telemetry.request(method, route_of(urlparse(self.path).path), self.headers) as span:
                status, body = self._answer(method)
                span.status(status)
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _answer(self, method):
            n = int(self.headers.get("Content-Length") or 0)
            if n > (MAX_DRAFT_BODY if urlparse(self.path).path == "/api/drafts" else MAX_BODY):
                return 400, {"error": "bad_request", "message": "Body too large"}
            raw = self.rfile.read(n) if n else b""
            try:
                return api.handle(method, self.path, self.headers.get("Authorization"), raw)
            except Exception:
                log.exception("officer api error")
                return 503, {"error": "store_unavailable", "message": "Try again"}

        def do_GET(self):
            self._run("GET")

        def do_POST(self):
            self._run("POST")

        def log_message(self, fmt, *args):   # the decisions are logged above, without tokens
            pass

    return Handler


def api_from_env() -> OfficerApi:
    from .holds import store_from_env
    from .notices import notice_store_from_env
    from .server import _cert_files, build_delivery
    mode = os.environ.get("OFFICER_API_AUTH", "entra").lower()
    if mode == "off":
        if os.environ.get("HOLD_STORE") == "azure":
            raise SystemExit("OFFICER_API_AUTH=off is for local development; it is refused with HOLD_STORE=azure")
        auth = NoAuth()
    else:
        auth = EntraTokens(os.environ.get("OFFICER_API_TENANT_ID", ""),
                           [a.strip() for a in os.environ.get("OFFICER_API_AUDIENCE", "").split(",") if a.strip()],
                           os.environ.get("OFFICER_API_ROLE", "Holds.Review"),
                           scope=os.environ.get("OFFICER_API_SCOPE", "Holds.Access"),
                           appeal_role=os.environ.get("OFFICER_API_APPEAL_ROLE", "Holds.Appeal"),
                           drafts_role=os.environ.get("OFFICER_API_DRAFTS_ROLE", "Drafts.Register"))
    if not os.environ.get("DELIVERY"):
        raise SystemExit("the officer API needs DELIVERY (smtp, or mock to test); use the gateway's settings")
    cert, key, _ = _cert_files()
    try:
        from checker.check import load_pack
        set_pack(load_pack())
    except Exception as e:   # the API still works; reasons fall back to the stored words
        log.warning("pack not loaded for reason titles: %s", type(e).__name__)
    from .audit import audit_from_env
    from .drafts import drafts_from_env
    drafts = drafts_from_env()
    checker = None
    if drafts is not None:
        # The gateway's check, with the same settings (PACK, MODEL, approved set), for POST /api/drafts.
        from checker.check import Checker

        from .approved_set import source_from_env as approved_source_from_env
        checker = Checker()
        source = approved_source_from_env()
        if source is not None:
            source.refresh()
            source.start()
            checker.approved_source = source
    from .events import sink_from_env
    return OfficerApi(store_from_env(), build_delivery(cert, key), notice_store_from_env(), auth, audit_from_env(),
                      checker=checker, drafts=drafts, events=sink_from_env())


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("azure").setLevel(logging.WARNING)
    telemetry.setup(service="context-mail-gateway-officer")  # on with APPLICATIONINSIGHTS_CONNECTION_STRING, unless TELEMETRY=off
    from .server import build_commit
    log.info("build %s", build_commit())
    api = api_from_env()
    telemetry.observe("gateway.holds.pending", lambda: pending_by_queue(api.store))
    if api.events is not None:
        telemetry.observe("gateway.events.queued", lambda: len(api.events.queue))
    if os.environ.get("TLS_CERT_SECRET_URI"):
        from .server import _key_vault_secret, _watch_certificate
        try:
            _, version = _key_vault_secret(os.environ["TLS_CERT_SECRET_URI"])
        except Exception:
            version = None
        _watch_certificate(os.environ["TLS_CERT_SECRET_URI"], version,
                           float(os.environ.get("CERT_CHECK_SECONDS", "300")))
    port = int(os.environ.get("OFFICER_API_PORT", "8080"))
    srv = ThreadingHTTPServer(("0.0.0.0", port), make_handler(api))   # noqa: S104 (in a container, behind the platform ingress)
    log.info("officer api on %s, auth %s, delivery %s, holds %s, telemetry %s", port, type(api.auth).__name__,
             type(api.delivery).__name__, type(api.store).__name__, "on" if telemetry.enabled() else "off")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    sys.exit(main())
