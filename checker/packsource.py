"""A pack from a container registry: `PACK=oci://<registry>/<repository>:<tag>`.

A company's own pack (its approved text, its images, its questions) usually
can't live in a public image. Build it as a one-layer image instead, push it
to the registry the gateway already pulls from, and point PACK at it:

    # Dockerfile next to pack.yaml, in your private repo
    FROM scratch
    COPY . /pack/

    docker build -t <registry>/packs/<name>:<version> . && docker push <registry>/packs/<name>:<version>

At start the gateway reads the image's manifest and layers with its managed
identity (AcrPull, which it has for its own image), checks each layer's
digest, and unpacks it into a temporary folder: no shell, no links, no paths
outside the folder. Pin a digest (`@sha256:...`) to make a deploy exact; a
tag is resolved once, at start, and the digest is logged. If the pack can't
be read the gateway doesn't start, so Exchange keeps the mail queued.
"""
from __future__ import annotations

import hashlib
import io
import logging
import tarfile
import tempfile
from pathlib import Path

log = logging.getLogger("checker.packsource")

MANIFEST_TYPES = ", ".join([
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
])
MAX_LAYER = 50 * 1024 * 1024


def parse_ref(ref: str) -> tuple[str, str, str]:
    """oci://registry/repo/name:tag or @sha256:... -> (registry, repository, reference)."""
    rest = ref.removeprefix("oci://")
    registry, _, path = rest.partition("/")
    if not registry or not path:
        raise ValueError(f"not a pack reference: {ref!r}")
    if "@" in path:
        repo, reference = path.split("@", 1)
    elif ":" in path.rsplit("/", 1)[-1]:
        repo, reference = path.rsplit(":", 1)
    else:
        repo, reference = path, "latest"
    return registry, repo, reference


class AcrClient:
    """Pull with an Entra token, exchanged for a registry token (ACR's documented flow)."""

    def __init__(self, registry: str, credential=None, http=None):
        self.registry = registry
        self._credential = credential
        self._http = http

    def _requests(self):
        if self._http is None:
            import requests
            self._http = requests
        return self._http

    def token(self, repo: str) -> str:
        if self._credential is None:
            from azure.identity import DefaultAzureCredential
            self._credential = DefaultAzureCredential()
        aad = self._credential.get_token("https://management.azure.com/.default").token
        http = self._requests()
        r = http.post(f"https://{self.registry}/oauth2/exchange", timeout=20,
                      data={"grant_type": "access_token", "service": self.registry, "access_token": aad})
        r.raise_for_status()
        r = http.post(f"https://{self.registry}/oauth2/token", timeout=20,
                      data={"grant_type": "refresh_token", "service": self.registry,
                            "scope": f"repository:{repo}:pull", "refresh_token": r.json()["refresh_token"]})
        r.raise_for_status()
        return r.json()["access_token"]

    def get(self, url: str, token: str, accept: str | None = None):
        headers = {"Authorization": f"Bearer {token}"}
        if accept:
            headers["Accept"] = accept
        r = self._requests().get(url, headers=headers, timeout=60)
        r.raise_for_status()
        return r


def _safe_extract(blob: bytes, dest: Path) -> None:
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:*") as tar:
        for m in tar.getmembers():
            name = m.name.lstrip("./")
            if not name or m.issym() or m.islnk() or m.isdev() or ".." in Path(name).parts or name.startswith("/"):
                if name and not m.isdir():
                    log.warning("pack layer: skipped %s", m.name)
                continue
            # Whiteout files from image layers are not part of a pack.
            if Path(name).name.startswith(".wh."):
                continue
            target = dest / name
            if m.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif m.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                f = tar.extractfile(m)
                target.write_bytes(f.read() if f else b"")


def fetch(ref: str, dest: Path | None = None, client: AcrClient | None = None) -> tuple[Path, str]:
    """Download and unpack the pack image. Returns (folder holding pack.yaml, manifest digest)."""
    registry, repo, reference = parse_ref(ref)
    client = client or AcrClient(registry)
    token = client.token(repo)
    r = client.get(f"https://{registry}/v2/{repo}/manifests/{reference}", token, MANIFEST_TYPES)
    digest = r.headers.get("Docker-Content-Digest") or "sha256:" + hashlib.sha256(r.content).hexdigest()
    if reference.startswith("sha256:") and digest != reference:
        raise ValueError(f"manifest digest {digest} is not the pinned {reference}")
    manifest = r.json()
    dest = Path(dest or tempfile.mkdtemp(prefix="pack-"))
    for layer in manifest.get("layers", []):
        if int(layer.get("size", 0)) > MAX_LAYER:
            raise ValueError(f"pack layer {layer['digest']} is too large")
        blob = client.get(f"https://{registry}/v2/{repo}/blobs/{layer['digest']}", token).content
        algo, _, want = layer["digest"].partition(":")
        if algo != "sha256" or hashlib.sha256(blob).hexdigest() != want:
            raise ValueError(f"pack layer {layer['digest']} does not match its digest")
        _safe_extract(blob, dest)
    found = sorted(dest.rglob("pack.yaml"), key=lambda p: len(p.parts))
    if not found:
        raise ValueError(f"no pack.yaml in {ref}")
    log.info("pack %s loaded from %s@%s", found[0].parent.name, f"{registry}/{repo}", digest)
    return found[0].parent, digest
