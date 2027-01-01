"""Draft registration: the whole check before send, and a send with no model call after it.

A CRM that writes email for its users can register each draft before the user sends it:

    POST /api/drafts   {"draft_id": "...", "mime": "<base64 of the RFC 5322 message>"}   Drafts.Register

The officer API runs the same check the gateway runs on transport (same pack, same
questions, the quoted thread as context) and answers with the route and the findings, so
the CRM can show them before anything is sent. When the route is send, it stores a
registration and returns a reference, "Ref D-XXXXXXXXXXXX", for the email's footer.

On transport the gateway finds the reference (checker/fingerprint.py), takes the line out
and compares the email with the registration:

- same content fingerprint, same sender, a registered recipient, same pack, not expired:
  the code checks run again (approved text, withdrawn claims, stage 0), the registered
  model answers stand for the model's, and no model is called. Audit event `registered_send`.
- same sender, pack and recipients, but the content changed: if the sender added sentences or
  changed some (at least half of the registered ones still there), the model judges the new
  sentences, with the registered rest as context; any other change, the whole email is judged
  as if it had no reference.
- no registration, expired, another sender, another recipient, another pack, or the store
  can't be read: the whole email is judged, as for any email. Nothing is sent on a
  registration alone, and a failure here never skips the check.

The registration keeps no email text: a content fingerprint, salted sentence hashes, the
sender and recipients as SHA-256, the pack's identity and the model's scores. Stores: an
Azure blob container (a lifecycle rule deletes registrations after their expiry), a folder,
or memory for tests. DRAFT_STORE=off (the default) turns registration off; the gateway
then judges every email whole, reference or not.
"""
from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import secrets
import time
import uuid
from email import message_from_bytes, policy
from email.utils import getaddresses
from pathlib import Path

from checker.check import Checker, Prior
from checker.fingerprint import REF_ALPHABET, fingerprint, sentence_hashes, strip_ref
from checker.model import ModelUnavailable

from .audit import AuditWriteError, address_hash, checked_record, pack_identity, questions_hash

log = logging.getLogger("gateway.drafts")

TTL_DAYS = float(os.environ.get("DRAFT_TTL_DAYS", "14"))
MAX_DRAFT_BYTES = int(os.environ.get("DRAFT_MAX_BYTES", str(4 * 1024 * 1024)))
MAX_DRAFT_ID = 100


class DraftStoreError(Exception):
    pass


def new_ref() -> str:
    return "D-" + "".join(secrets.choice(REF_ALPHABET) for _ in range(12))


def pack_key(pack: dict) -> dict:
    """What a registration is valid for: the pack's content hash, its registry digest when it came
    from one, and the question set. A new pack makes every earlier registration count for nothing."""
    ident = pack_identity(pack)
    return {"hash": ident["hash"], "image_digest": ident.get("image_digest"), "questions_sha256": questions_hash(pack)}


# ---------------------------------------------------------------- stores

class MemoryDrafts:
    def __init__(self) -> None:
        self.items: dict[str, dict] = {}

    def put(self, reg: dict) -> None:
        self.items[reg["ref"]] = json.loads(json.dumps(reg))

    def get(self, ref: str) -> dict | None:
        return self.items.get(ref)


class FileDrafts:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def put(self, reg: dict) -> None:
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            with open(self.root / f"{reg['ref']}.json", "x") as f:
                f.write(json.dumps(reg))
        except OSError as e:
            raise DraftStoreError(f"{type(e).__name__}: {e}") from e

    def get(self, ref: str) -> dict | None:
        p = self.root / f"{ref}.json"
        return json.loads(p.read_text()) if p.is_file() else None


class AzureDrafts:
    """Blob container `drafts` (DRAFT_CONTAINER) in the hold store's account. A lifecycle rule in
    infra/modules/gateway.bicep deletes a registration after DRAFT_TTL_DAYS plus one day."""

    def __init__(self, account_url: str, container=None, credential=None, name: str = "drafts") -> None:
        if container is None:
            from azure.identity import DefaultAzureCredential
            from azure.storage.blob import BlobServiceClient
            container = BlobServiceClient(account_url, credential=credential or DefaultAzureCredential()) \
                .get_container_client(name)
        self.container = container

    def put(self, reg: dict) -> None:
        try:
            self.container.upload_blob(f"{reg['ref']}.json", json.dumps(reg).encode("utf-8"), overwrite=False)
        except Exception as e:   # SDK errors come in many types
            raise DraftStoreError(f"{type(e).__name__}: {e}") from e

    def get(self, ref: str) -> dict | None:
        try:
            return json.loads(self.container.download_blob(f"{ref}.json").readall())
        except Exception as e:
            if type(e).__name__ == "ResourceNotFoundError":
                return None
            raise DraftStoreError(f"{type(e).__name__}: {e}") from e


def drafts_from_env():
    """DRAFT_STORE: off (the default), azure (the hold store's account, container DRAFT_CONTAINER,
    default `drafts`), file (DRAFT_DIR) or memory (one process only: tests)."""
    kind = os.environ.get("DRAFT_STORE", "off").strip().lower()
    if kind == "off":
        return None
    if kind == "azure":
        return AzureDrafts(os.environ.get("DRAFT_BLOB_URL") or os.environ["HOLD_BLOB_URL"],
                           name=os.environ.get("DRAFT_CONTAINER", "drafts"))
    if kind == "file":
        return FileDrafts(os.environ.get("DRAFT_DIR", "drafts"))
    if kind == "memory":
        return MemoryDrafts()
    raise SystemExit(f"DRAFT_STORE must be off, azure, file or memory, not {kind!r}")


# ---------------------------------------------------------------- registration (officer API)

def _addresses(msg) -> set[str]:
    return {a.strip().lower() for _, a in getaddresses([str(v) for v in msg.get_all("From") or []]) if a}


def _recipients(msg) -> list[str]:
    vals = [str(v) for k in ("To", "Cc", "Bcc") for v in msg.get_all(k) or []]
    return sorted({a.strip().lower() for _, a in getaddresses(vals) if a})


def register(checker: Checker, store, data: dict, caller: set[str] | None, audit=None,
             now: float | None = None) -> tuple[int, dict]:
    """POST /api/drafts. `caller`: the signed-in sender's addresses from the token; None only
    with local auth, where the draft's From is taken as the sender. Returns (status, body)."""
    if store is None:
        return 503, {"error": "not_configured", "message": "Draft registration is off at this gateway (DRAFT_STORE)"}
    draft_id = str(data.get("draft_id") or "").strip()
    if not draft_id or len(draft_id) > MAX_DRAFT_ID:
        return 400, {"error": "bad_request", "message": f"draft_id of 1 to {MAX_DRAFT_ID} characters is required"}
    try:
        raw = base64.b64decode(str(data.get("mime") or ""), validate=True)
    except (binascii.Error, ValueError):
        return 400, {"error": "bad_request", "message": "mime must be the message in base64"}
    if not raw or len(raw) > MAX_DRAFT_BYTES:
        return 400, {"error": "bad_request", "message": f"mime must be 1 to {MAX_DRAFT_BYTES} bytes"}
    msg = message_from_bytes(raw, policy=policy.default)
    senders = _addresses(msg)
    if len(senders) != 1:
        return 400, {"error": "bad_request", "message": "The draft needs one From address"}
    sender = next(iter(senders))
    if caller is not None and sender not in caller:
        return 403, {"error": "forbidden", "message": "The draft's From is not the signed-in sender"}
    recipients = _recipients(msg)
    if not recipients:
        return 400, {"error": "bad_request", "message": "The draft needs a To address"}

    ex = checker.extract(msg)
    _, ex = strip_ref(ex)   # a draft registered again: its old reference is not content
    check_id = str(uuid.uuid4())
    try:
        v = checker.check_extracted(ex)
    except ModelUnavailable as e:
        log.warning("draft check %s unavailable: %s", check_id, type(e).__name__)
        return 503, {"error": "check_unavailable", "message": "The check is unavailable; try again"}
    rec = {"check_id": check_id, "message_id": None, **v.record()}
    from .holds import returned_findings
    findings = [] if v.outcome == "send" else returned_findings({**rec, "route": v.route}, checker.pack)
    if v.outcome == "hold":
        findings = [{k: x for k, x in f.items() if k != "fix"} for f in findings]   # as the held notice
    body = {"check_id": check_id, "draft_id": draft_id, "outcome": v.outcome, "route": v.route,
            "findings": findings, "flags": v.flags, "ref": None, "footer_line": None, "expires": None}

    t = time.time() if now is None else now
    ref = new_ref() if v.outcome == "send" else None
    if audit is not None:
        event = checked_record(rec, v, checker.pack, checker.client, sender, recipients, event="registered")
        event["registration"] = {"ref": ref, "draft_id_sha256": address_hash(draft_id)}
        try:
            audit.append(event)
        except AuditWriteError as e:
            log.warning("audit write failed for draft check %s: %s", check_id, e)
            return 503, {"error": "store_unavailable", "message": "The check could not be recorded; try again"}
    if ref is None:
        log.info("draft %s", json.dumps({"check_id": check_id, "outcome": v.outcome, "route": v.route}))
        return 200, body
    salt = secrets.token_hex(8)
    reg = {"ref": ref, "check_id": check_id, "draft_id_sha256": address_hash(draft_id),
           "created": t, "expires": t + TTL_DAYS * 86400,
           "sender_sha256": address_hash(sender), "recipients_sha256": sorted(address_hash(r) for r in recipients),
           "fingerprint": fingerprint(ex), "salt": salt, "sentences": sentence_hashes(v.own_text, salt),
           "pack": pack_key(checker.pack), "answers": v.answers, "model": v.model}
    try:
        store.put(reg)
    except DraftStoreError as e:
        log.warning("draft %s not stored: %s", check_id, e)
        return 503, {**body, "error": "store_unavailable",
                     "message": "The draft passed the check but was not registered; the gateway will check it on send"}
    log.info("draft %s", json.dumps({"check_id": check_id, "outcome": "send", "ref": ref}))
    return 201, {**body, "ref": ref, "footer_line": f"Ref {ref}",
                 "expires": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(reg["expires"]))}


# ---------------------------------------------------------------- transport (gateway)

def resolve(store, ref: str, ex, pack: dict, mail_from: str, rcpt_tos: list[str],
            now: float | None = None) -> tuple[Prior | None, dict]:
    """(the Prior for the check, or None for a whole check; what the audit record says about the
    reference). Any doubt is None: the whole email is judged."""
    note = {"ref": ref, "match": "not_found"}
    if store is None:
        return None, {**note, "match": "not_configured"}
    try:
        reg = store.get(ref)
    except Exception as e:   # noqa: BLE001 (any store failure means a whole check, never a send)
        log.warning("draft store read failed for %s: %s", ref, type(e).__name__)
        return None, {**note, "match": "store_unavailable"}
    if not reg:
        return None, note
    note["registered_check_id"] = reg.get("check_id")
    t = time.time() if now is None else now
    if t >= float(reg.get("expires", 0)):
        return None, {**note, "match": "expired"}
    if address_hash(mail_from) != reg.get("sender_sha256"):
        return None, {**note, "match": "other_sender"}
    registered = set(reg.get("recipients_sha256") or [])
    if not rcpt_tos or any(address_hash(r) not in registered for r in rcpt_tos):
        return None, {**note, "match": "other_recipient"}
    if reg.get("pack") != pack_key(pack):
        return None, {**note, "match": "other_pack"}
    if fingerprint(ex) == reg.get("fingerprint"):
        return Prior("unchanged", ref=ref, answers=reg.get("answers") or {}), {**note, "match": "unchanged"}
    note["match"] = "added"   # the check says "changed" when more than sentences were added
    return Prior("added", ref=ref, sentences=frozenset(reg.get("sentences") or []), salt=reg.get("salt", "")), note
