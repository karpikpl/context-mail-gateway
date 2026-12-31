"""Officer API: held mail over HTTPS, for a review screen.

    python -m gateway.officer          # listens on OFFICER_API_PORT (8080)

    GET  /api/holds[?status=pending|all&limit=100]
    GET  /api/holds/{id}
    POST /api/holds/{id}/release      {"note": "...", "officer": "..."}
    POST /api/holds/{id}/return       {"reason": "...", "officer": "..."}
    GET  /api/audit?message_id=<Message-ID>   or   GET /api/audit/{sha256 of the Message-ID}
    GET  /healthz

Contract: docs/officer-api.md. Every call but /healthz needs an Entra access
token for the API's app registration with the app role OFFICER_API_ROLE
(Holds.Review); a delegated token must also carry the scope OFFICER_API_SCOPE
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

from .holds import AlreadyDecided, Held

log = logging.getLogger("gateway.officer")

MAX_BODY = 16 * 1024
MAX_REASON = 1000
HOLD_PATH = re.compile(r"^/api/holds/([0-9a-fA-F-]{36})(?:/(release|return))?$")
AUDIT_PATH = re.compile(r"^/api/audit/([0-9a-f]{64})$")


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
                 scope: str = "Holds.Access"):
        if not tenant or not audiences:
            raise SystemExit("OFFICER_API_TENANT_ID and OFFICER_API_AUDIENCE are required")
        self.tenant, self.audiences, self.role, self.scope = tenant.lower(), audiences, role, scope
        self.issuers = {f"https://login.microsoftonline.com/{self.tenant}/v2.0", f"https://sts.windows.net/{self.tenant}/"}
        self._key_for = key_for or self._jwks_key

    def _jwks_key(self, token: str):
        import jwt
        if not hasattr(self, "_jwks"):
            self._jwks = jwt.PyJWKClient(
                f"https://login.microsoftonline.com/{self.tenant}/discovery/v2.0/keys", cache_keys=True, lifespan=3600)
        return self._jwks.get_signing_key_from_jwt(token).key

    def actor(self, authorization: str | None) -> dict:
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
        if self.role not in roles:
            raise AuthError(403, "forbidden", f"The caller does not have the {self.role} role")
        if scopes:   # delegated: a signed-in person, through an app that asked for the scope
            if self.scope not in scopes:
                raise AuthError(403, "forbidden", f"The token was not issued for the {self.scope} scope")
            return {"type": "user", "oid": claims["oid"],
                    "upn": claims.get("preferred_username") or claims.get("upn") or claims.get("unique_name", ""),
                    "name": claims.get("name", ""), "via_app": claims.get("azp") or claims.get("appid", "")}
        return {"type": "app", "oid": claims["oid"], "app_id": claims.get("azp") or claims.get("appid", "")}


class NoAuth:
    """Local development only."""

    def actor(self, authorization):
        return {"type": "user", "oid": "local", "upn": "local-reviewer", "name": "Local reviewer"}


def actor_label(actor: dict) -> str:
    return actor.get("upn") or actor["oid"] if actor["type"] == "user" else f"app:{actor.get('app_id') or actor['oid']}"


# ------------------------------------------------------------------ views

def _iso(t: float | None) -> str | None:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if t else None


STATUS = {None: "pending", "released": "released", "returned": "returned", "rejected": "rejected",
          "releasing": "in_progress", "returning": "in_progress"}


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


# ------------------------------------------------------------------ the service

def _is_not_found(e: Exception) -> bool:
    """True when a hold store says "no such hold": KeyError (memory), FileNotFoundError (file) or
    Azure's ResourceNotFoundError. Compared by class name because the Azure packages are optional
    and are not imported in local mode."""
    return type(e).__name__ in ("KeyError", "ResourceNotFoundError", "FileNotFoundError")


class OfficerApi:
    """The operations, without HTTP. Each returns (status, body)."""

    def __init__(self, store, delivery, notices, auth, audit=None):
        self.store, self.delivery, self.notices, self.auth, self.audit = store, delivery, notices, auth, audit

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
        try:
            self.audit.append(decision_record(event, h, who))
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
        try:
            actor = self.auth.actor(authorization)
        except AuthError as e:
            return e.status, {"error": e.code, "message": str(e)}
        if method == "GET" and url.path == "/api/holds":
            return self.list(actor, parse_qs(url.query))
        if method == "GET" and url.path == "/api/audit":
            from .audit import message_hash
            return self.audit_records(message_hash((parse_qs(url.query).get("message_id") or [""])[0]))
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
        try:
            data = json.loads(body or b"{}")
            if not isinstance(data, dict):
                raise ValueError
        except ValueError:
            return 400, {"error": "bad_request", "message": "The body must be a JSON object"}
        return self.release(actor, hold_id, data) if action == "release" else self.return_(actor, hold_id, data)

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
        holds = self.store.pending()[:limit] if status == "pending" else self.store.recent(limit)
        log.info("officer list %s", json.dumps({"by": actor_label(actor), "status": status, "count": len(holds)}))
        return 200, {"holds": [hold_view(h) for h in holds]}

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
        return 200, {**hold_view(h), "audit": self._audit("released", h, actor, detail)}

    def return_(self, actor: dict, hold_id: str, data: dict) -> tuple[int, dict]:
        reason = str(data.get("reason") or "").strip()
        if not reason or len(reason) > MAX_REASON:
            return 400, {"error": "reason_required", "message": f"A reason of 1 to {MAX_REASON} characters is required"}
        if self._get(hold_id) is None:
            return 404, {"error": "not_found", "message": "No such hold"}
        if self.notices is None:
            return 503, {"error": "store_unavailable", "message": "No notice store configured"}
        detail = self._detail(actor, "return", data, reason=reason)
        try:
            h, n = self.store.return_to_sender(hold_id, actor_label(actor), reason, self.notices, detail,
                                                pack=_PACK)
        except AlreadyDecided as e:
            return 409, {"error": "already_decided", "message": str(e), "hold": hold_view(e.held)}
        log.info("officer decision %s", json.dumps({"hold": hold_id, "action": "return", "actor_type": actor["type"],
                                                    "actor": actor_label(actor), "notice": n.id}))
        return 200, {**hold_view(h), "audit": self._audit("returned", h, actor, detail)}


def make_handler(api: OfficerApi):
    class Handler(BaseHTTPRequestHandler):
        server_version = "officer-api"
        sys_version = ""

        def _run(self, method):
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_BODY:
                status, body = 400, {"error": "bad_request", "message": "Body too large"}
            else:
                raw = self.rfile.read(n) if n else b""
                try:
                    status, body = api.handle(method, self.path, self.headers.get("Authorization"), raw)
                except Exception:
                    log.exception("officer api error")
                    status, body = 503, {"error": "store_unavailable", "message": "Try again"}
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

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
                           scope=os.environ.get("OFFICER_API_SCOPE", "Holds.Access"))
    if not os.environ.get("DELIVERY"):
        raise SystemExit("the officer API needs DELIVERY (smtp, or mock to test); use the gateway's settings")
    cert, key, _ = _cert_files()
    try:
        from checker.check import load_pack
        set_pack(load_pack())
    except Exception as e:   # the API still works; reasons fall back to the stored words
        log.warning("pack not loaded for reason titles: %s", type(e).__name__)
    from .audit import audit_from_env
    return OfficerApi(store_from_env(), build_delivery(cert, key), notice_store_from_env(), auth, audit_from_env())


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("azure").setLevel(logging.WARNING)
    from .server import build_commit
    log.info("build %s", build_commit())
    api = api_from_env()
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
    log.info("officer api on %s, auth %s, delivery %s, holds %s", port, type(api.auth).__name__,
             type(api.delivery).__name__, type(api.store).__name__)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    sys.exit(main())
