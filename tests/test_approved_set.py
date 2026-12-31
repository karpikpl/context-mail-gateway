"""A live approved set: read from a versioned store with a version check, and fail closed when it can't be confirmed."""
import json
import smtplib
from datetime import datetime, timezone
import socket
from email.message import EmailMessage

import pytest
from aiosmtpd.controller import Controller

from checker.check import ApprovedSetStale, Checker
from checker.model import MockDecisionClient
from gateway.approved_set import ApprovedSource, BadSet, canonical_sha256, parse, parse_pointer, source_from_env
from gateway.audit import MemoryAudit, checked_record
from gateway.delivery import MockDelivery
from gateway.server import TEMPFAIL, GatewayHandler

PACK_BLOCKS = json.load(open("packs/pharma/approved.json"))["blocks"]
DOSE = next(b for b in PACK_BLOCKS if b["id"] == "PA-DOSE-03")
WITHOUT_DOSE = [b for b in PACK_BLOCKS if b["id"] != "PA-DOSE-03"]
NEW = {"id": "PA-NEW-04", "kind": "claim", "name": "the approved Product A claim \u201cProduct A comes in a prefilled pen\u201d",
       "text": "Product A comes in a prefilled pen that you keep in the refrigerator."}
URL = "https://library.blob.core.windows.net/approved-set/current.json"
WALL = 1_800_000_000.0


def set_body(blocks, sha=None, version="v7"):
    return json.dumps({"sha256": sha or canonical_sha256(blocks), "data_version": version, "blocks": blocks}).encode()


def pointer_body(blocks, checked=WALL, sha=None):
    sha = sha or canonical_sha256(blocks)
    return json.dumps({"sha256": sha, "data_version": "v7", "count": len(blocks), "set": f"sets/{sha}.json",
                       "checked_at": datetime.fromtimestamp(checked, timezone.utc).isoformat()}).encode()


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


class Store:
    """A fake blob store: the pointer and sets by name, ETags, the requests it was sent."""

    def __init__(self):
        self.blobs, self.etags, self.seen, self.down = {}, {}, [], False

    def put(self, name, body):
        self.blobs[name] = body
        self.etags[name] = f'"{len(self.seen)}-{len(body)}"'

    def __call__(self, url, headers):
        self.seen.append((url, dict(headers)))
        if self.down:
            raise OSError("no route (test)")
        name = url.split("/approved-set/", 1)[1]
        if name not in self.blobs:
            return 404, b"", {}
        if headers.get("If-None-Match") == self.etags[name]:
            return 304, b"", {}
        return 200, self.blobs[name], {"etag": self.etags[name]}


def publish(store, blocks, checked=WALL):
    sha = canonical_sha256(blocks)
    store.put(f"sets/{sha}.json", set_body(blocks))
    store.put("current.json", pointer_body(blocks, checked))


def source(store, max_age=300.0):
    clock, wall = Clock(1000.0), Clock(WALL)
    return ApprovedSource(URL, lambda: "token", max_age=max_age, get=store, clock=clock, wall=wall), clock, wall


def test_a_set_is_accepted_only_when_its_hash_matches_its_blocks():
    s = parse(set_body(PACK_BLOCKS))
    assert [b.id for b in s.blocks] == [b["id"] for b in PACK_BLOCKS] and s.data_version == "v7"
    for bad in (set_body(PACK_BLOCKS, sha="0" * 64), set_body([]), b"not json",
                set_body([{**DOSE, "kind": "poem"}]), set_body([{"id": "X", "kind": "claim"}], sha="0" * 64)):
        with pytest.raises(BadSet):
            parse(bad)
    for bad in (b"{}", pointer_body(PACK_BLOCKS).replace(b"sets/", b"../"), b'{"sha256": "x", "set": "s", "checked_at": "now"}'):
        with pytest.raises(BadSet):
            parse_pointer(bad)


def test_it_checks_the_version_with_the_pointers_etag_and_reads_a_set_only_when_it_moved():
    store = Store()
    publish(store, PACK_BLOCKS)
    src, clock, wall = source(store)
    assert src.refresh() and src.current()[1]
    first = src.current()[0]
    assert [u.rsplit("/", 1)[1] for u, _ in store.seen] == ["current.json", f"{first.sha256}.json"]
    assert store.seen[0][1]["Authorization"] == "Bearer token" and "If-None-Match" not in store.seen[0][1]
    clock.t += 30
    assert src.refresh() and store.seen[-1][1]["If-None-Match"] == store.etags["current.json"]   # 304
    wall.t += 60
    store.put("current.json", pointer_body(PACK_BLOCKS, checked=wall.t))                       # heartbeat only
    n = len(store.seen)
    assert src.refresh() and len(store.seen) == n + 1 and src.current()[0] is first             # no set read
    publish(store, WITHOUT_DOSE + [NEW], checked=wall.t)
    assert src.refresh() and src.current()[0].sha256 == canonical_sha256(WITHOUT_DOSE + [NEW])


def test_a_bad_answer_keeps_the_last_good_set():
    store = Store()
    publish(store, PACK_BLOCKS)
    src, clock, wall = source(store)
    src.refresh()
    first = src.current()[0]
    store.put("current.json", pointer_body(NEW and [NEW], sha="1" * 64))   # points to a set that isn't there
    assert not src.refresh() and src.current()[0] is first
    store.put(f"sets/{'2' * 64}.json", set_body([NEW]))
    store.put("current.json", pointer_body([NEW], sha="2" * 64))           # a set whose hash isn't the pointer's
    assert not src.refresh() and src.current()[0] is first
    store.down = True
    assert not src.refresh() and src.current()[0] is first


def test_it_is_stale_when_the_publisher_stops_or_the_store_cant_be_reached():
    store = Store()
    publish(store, PACK_BLOCKS)
    src, clock, wall = source(store, max_age=300)
    src.refresh()
    wall.t += 299
    clock.t += 299
    assert src.refresh() and src.current()[1]                 # 304, the pointer checked 299 s ago
    wall.t += 2
    assert not src.current()[1] and src.info()["fresh"] is False   # the publisher stopped
    publish(store, PACK_BLOCKS, checked=wall.t)
    assert src.refresh() and src.current()[1]
    store.down = True
    clock.t += 301
    wall.t += 1
    assert not src.refresh() and not src.current()[1]         # the store can't be reached


def checker_with(src):
    c = Checker(client=MockDecisionClient())
    c.approved_source = src
    return c


def loaded(blocks, max_age=300.0):
    store = Store()
    publish(store, blocks)
    src, clock, wall = source(store, max_age=max_age)
    assert src.refresh()
    return src, clock, wall


def test_a_withdrawn_claim_is_not_approved_text_and_a_new_one_is():
    src, _, _ = loaded(WITHOUT_DOSE + [NEW])
    c = checker_with(src)
    v = c.check("Dosing", f"Hi Dr. Moss,\n{DOSE['text']}\nSam")
    # Read as the rep's own words: the model gets the sentence, not an [APPROVED:...] marker.
    assert "PA-DOSE-03" not in v.approved_ids and "[APPROVED:" not in v.review_text and "recommended dose" in v.review_text
    assert v.approved_set["sha256"] == canonical_sha256(WITHOUT_DOSE + [NEW]) and v.approved_set["fresh"]
    assert c.check("Pen", f"Hi Dr. Moss,\n{NEW['text']}\nSam").approved_ids == ["PA-NEW-04"]


def test_a_stale_set_holds_back_only_email_with_approved_text():
    src, clock, wall = loaded(PACK_BLOCKS)
    wall.t += 301                                        # the publisher stopped checking
    c = checker_with(src)
    with pytest.raises(ApprovedSetStale):
        c.check("Dosing", f"Hi Dr. Moss,\n{DOSE['text']}\nSam")
    with pytest.raises(ApprovedSetStale):                # an edited block counts too
        c.check("Dosing", "Hi Dr. Moss,\n" + DOSE["text"].replace("every two", "every three") + "\nSam")
    v = c.check("Thursday", "Hi Dr. Moss,\nThursday at 3 works for me.\nSam")
    assert v.outcome == "send" and v.approved_set["fresh"] is False


def test_before_the_first_load_the_packs_text_decides_what_waits():
    store = Store()
    store.down = True
    src, _, _ = source(store)
    assert not src.refresh()
    c = checker_with(src)
    with pytest.raises(ApprovedSetStale):
        c.check("Dosing", f"Hi Dr. Moss,\n{DOSE['text']}\nSam")
    assert c.check("Thursday", "Hi Dr. Moss,\nThursday at 3 works for me.\nSam").outcome == "send"


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_the_gateway_answers_451_and_sends_nothing_while_the_set_is_stale():
    src, clock, wall = loaded(PACK_BLOCKS)
    wall.t += 1000
    h = GatewayHandler(checker_with(src), MockDelivery(), check_timeout=5.0, audit=MemoryAudit())
    ctl = Controller(h, hostname="127.0.0.1", port=free_port())
    ctl.start()
    try:
        m = EmailMessage()
        m["From"], m["To"], m["Subject"] = "sam@rep.example", "dr.moss@clinic.example", "Dosing"
        m.set_content(f"Hi Dr. Moss,\n{DOSE['text']}\nSam")
        with pytest.raises(smtplib.SMTPDataError) as e, smtplib.SMTP("127.0.0.1", ctl.port) as s:
            s.sendmail("sam@rep.example", ["dr.moss@clinic.example"], m.as_bytes())
        assert f"{e.value.smtp_code} {e.value.smtp_error.decode()}" == TEMPFAIL
        assert h.delivery.sent == [] and h.holds.pending() == [] and h.audit.items == {}
    finally:
        ctl.stop()


def test_the_audit_record_names_the_set_the_check_used():
    src, _, _ = loaded(PACK_BLOCKS)
    c = checker_with(src)
    v = c.check("Dosing", f"Hi Dr. Moss,\n{DOSE['text']}\n{PACK_BLOCKS[-1]['text']}\nSam")
    rec = checked_record({"check_id": "c1", "message_id": "<m@rep.example>", **v.record()}, v, c.pack, c.client,
                         "sam@rep.example", ["dr.moss@clinic.example"])
    used = rec["approved_blocks"]["set"]
    assert used["sha256"] == canonical_sha256(PACK_BLOCKS) and used["data_version"] == "v7" and used["source"] == "store"
    assert "PA-DOSE-03" in rec["approved_blocks"]["matched"]
    plain = Checker(client=MockDecisionClient())
    v2 = plain.check("Thursday", "Thursday at 3 works.")
    rec2 = checked_record({"check_id": "c2", "message_id": None, **v2.record()}, v2, plain.pack, plain.client, "a@b.c", [])
    assert rec2["approved_blocks"]["set"]["source"] == "pack"


def test_settings_need_an_https_blob_url(monkeypatch):
    monkeypatch.delenv("APPROVED_SET_URL", raising=False)
    assert source_from_env() is None
    for bad in ("http://library.blob.core.windows.net/approved-set/current.json", "https://claims.example/current.json"):
        monkeypatch.setenv("APPROVED_SET_URL", bad)
        with pytest.raises(SystemExit):
            source_from_env()
    # The identity package is in the azure extra, which a plain `uv sync` leaves out.
    import sys
    import types
    monkeypatch.setitem(sys.modules, "azure", types.ModuleType("azure"))
    monkeypatch.setitem(sys.modules, "azure.identity", types.SimpleNamespace(DefaultAzureCredential=lambda: None))
    monkeypatch.setenv("APPROVED_SET_URL", URL)
    assert source_from_env().poll == 30.0
