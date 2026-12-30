import gzip
import hashlib
import io
import json
import tarfile
from email.message import EmailMessage

import pytest

from checker import packsource
from checker.check import Checker, load_pack


def layer(files: dict[str, bytes], extra=None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        for info in extra or []:
            tar.addfile(info)
    return gzip.compress(buf.getvalue())


class Resp:
    def __init__(self, content: bytes, headers=None):
        self.content, self.headers = content, headers or {}

    def json(self):
        return json.loads(self.content)


class FakeAcr:
    def __init__(self, blob: bytes, digest: str | None = None):
        self.blob = blob
        self.digest = digest or "sha256:" + hashlib.sha256(blob).hexdigest()
        self.manifest = json.dumps({"layers": [{"digest": self.digest, "size": len(blob)}]}).encode()
        self.repos = []

    def token(self, repo):
        self.repos.append(repo)
        return "t"

    def get(self, url, token, accept=None):
        if "/manifests/" in url:
            return Resp(self.manifest, {"Docker-Content-Digest": "sha256:" + hashlib.sha256(self.manifest).hexdigest()})
        return Resp(self.blob)


PACK_YAML = (b"pack: private-test\nversion: '1'\nlanguage: en\nroutes: [send, return, hold_compliance]\n"
             b"questions: []\napproved_image_urls:\n  https://assets.example.com/banner.1234.png: AST-1\n")


def test_parse_ref():
    assert packsource.parse_ref("oci://r.example.io/packs/acme:1.2") == ("r.example.io", "packs/acme", "1.2")
    assert packsource.parse_ref("oci://r.example.io/packs/acme@sha256:ab") == ("r.example.io", "packs/acme", "sha256:ab")
    assert packsource.parse_ref("oci://r.example.io:5000/acme") == ("r.example.io:5000", "acme", "latest")
    with pytest.raises(ValueError):
        packsource.parse_ref("oci://nothing")


def test_fetch_unpacks_the_pack_and_skips_unsafe_members(tmp_path):
    link = tarfile.TarInfo("pack/evil")
    link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
    blob = layer({"pack/pack.yaml": PACK_YAML, "pack/approved.json": b'{"blocks": []}',
                  "../escape.txt": b"no"}, [link])
    acr = FakeAcr(blob)
    folder, digest = packsource.fetch("oci://r.example.io/packs/acme:1", tmp_path / "x", client=acr)
    assert (folder / "pack.yaml").read_bytes() == PACK_YAML and digest.startswith("sha256:")
    assert not (folder / "evil").exists() and not (tmp_path / "escape.txt").exists()
    assert acr.repos == ["packs/acme"]


def test_a_layer_that_does_not_match_its_digest_is_refused(tmp_path):
    acr = FakeAcr(layer({"pack/pack.yaml": PACK_YAML}), digest="sha256:" + "0" * 64)
    with pytest.raises(ValueError, match="does not match"):
        packsource.fetch("oci://r.example.io/packs/acme:1", tmp_path, client=acr)


def test_a_pinned_digest_must_match_the_manifest(tmp_path):
    acr = FakeAcr(layer({"pack/pack.yaml": PACK_YAML}))
    with pytest.raises(ValueError, match="pinned"):
        packsource.fetch("oci://r.example.io/packs/acme@sha256:" + "1" * 64, tmp_path, client=acr)


def test_load_pack_from_oci(monkeypatch, tmp_path):
    acr = FakeAcr(layer({"pack/pack.yaml": PACK_YAML}))
    monkeypatch.setattr(packsource, "AcrClient", lambda registry: acr)
    pack = load_pack("oci://r.example.io/packs/acme:1")
    assert pack["pack"] == "private-test" and pack["_source"].startswith("r.example.io/packs/acme:1@sha256:")


def html_email(src: str) -> EmailMessage:
    m = EmailMessage()
    m["Subject"] = "Visit on Tuesday"
    m.set_content("See you on Tuesday at 10.")
    m.add_alternative(f'<p>See you on Tuesday at 10.</p><img src="{src}" alt="banner">', subtype="html")
    return m


def test_an_approved_hosted_image_is_not_held_and_any_other_is(checker):
    checker.approved_urls = {"https://assets.example.com/banner.1234.png": "AST-1"}
    ok = checker.check_message(html_email("https://assets.example.com/banner.1234.png"))
    assert "remote-image" not in " ".join(r.id for r in ok.reasons)
    other = checker.check_message(html_email("https://assets.example.com/banner.9999.png"))
    assert any(r.id == "remote-image" for r in other.reasons) and other.outcome == "hold"


def test_the_public_packs_still_hold_every_remote_image():
    v = Checker(pack="pharma").check_message(html_email("https://assets.example.com/banner.1234.png"))
    assert any(r.id == "remote-image" for r in v.reasons)
