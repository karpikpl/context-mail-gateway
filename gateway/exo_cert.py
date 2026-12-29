"""Is the connecting client Exchange Online? Ask for its TLS certificate.

Exchange Online can present a certificate for mail.protection.outlook.com when
the receiving server asks for one during STARTTLS. Hybrid Exchange receive
connectors identify Exchange Online this way. The gateway does the same, behind
the tenant header check.

EXO_CLIENT_CERT:
- off:     don't ask for a client certificate
- log:     ask, accept the session whatever the answer, log what was presented
- require: ask, and refuse every command after STARTTLS (554) unless the
           certificate chains to a trusted root and names Exchange Online

Why the check is not left to OpenSSL: Exchange Online's certificate carries the
serverAuth extended key usage only (read 29 Dec 2026 from its STARTTLS
handshake). OpenSSL, asked to verify a client certificate, also requires
clientAuth and aborts the handshake, so Exchange would queue the mail. The
gateway therefore asks for the certificate, accepts whatever arrives at the TLS
layer, and validates it afterwards in Python with cryptography's X.509
verifier: the chain the client sent, against the system and certifi roots, as a
server certificate for an Exchange Online name. Python's ssl module has no
verify callback, so the accept-all callback is set on the context through
ctypes. Where that isn't possible (OpenSSL linked statically into Python, as in
some standalone builds), log mode doesn't ask and says so, and require mode
refuses to start.
"""
from __future__ import annotations

import ctypes
import datetime
import functools
import logging
import os
import ssl
import warnings

log = logging.getLogger("gateway")

EXO_NAME = "mail.protection.outlook.com"
MODES = ("off", "log", "require")

_VERIFY_CB_TYPE = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_int, ctypes.c_void_p)
# Kept for the life of the process: OpenSSL holds a pointer to it.
_ACCEPT_ANY = _VERIFY_CB_TYPE(lambda preverify_ok, store_ctx: 1)


def mode_from_env() -> str:
    m = os.environ.get("EXO_CLIENT_CERT", "log").strip().lower()
    if m not in MODES:
        raise ValueError(f"EXO_CLIENT_CERT must be one of {MODES}, not {m!r}")
    return m


def _libssl():
    """The OpenSSL that Python's ssl module uses, or None."""
    try:
        import _ssl
        lib = ctypes.CDLL(getattr(_ssl, "__file__", None))
        lib.OpenSSL_version_num.restype = ctypes.c_ulong
        if lib.OpenSSL_version_num() != ssl.OPENSSL_VERSION_NUMBER:
            return None
        lib.SSL_CTX_get_verify_mode.argtypes = [ctypes.c_void_p]
        lib.SSL_CTX_get_verify_mode.restype = ctypes.c_int
        lib.SSL_CTX_set_verify.argtypes = [ctypes.c_void_p, ctypes.c_int, _VERIFY_CB_TYPE]
        lib.SSL_CTX_set_verify.restype = None
        return lib
    except (OSError, AttributeError):
        return None


def request_client_cert(ctx: ssl.SSLContext, mode: str) -> bool:
    """Make a server context ask for a client certificate and accept any answer.

    True when the context now asks. Validation happens after the handshake."""
    if mode == "off":
        return False
    lib = _libssl()
    if lib is None:
        if mode == "require":
            raise RuntimeError("EXO_CLIENT_CERT=require needs Python's OpenSSL as a shared library")
        log.warning("client certificate check unavailable: OpenSSL is not reachable from ctypes; not asking")
        return False
    # The SSL_CTX pointer is the first field after the object header of
    # Python's SSLContext. Confirm it by reading the verify mode both ways
    # before writing anything through it.
    ptr = ctypes.c_void_p.from_address(id(ctx) + object.__basicsize__).value
    ctx.verify_mode = ssl.CERT_OPTIONAL
    seen_optional = lib.SSL_CTX_get_verify_mode(ptr)
    ctx.verify_mode = ssl.CERT_NONE
    seen_none = lib.SSL_CTX_get_verify_mode(ptr)
    if (seen_optional, seen_none) != (1, 0):
        if mode == "require":
            raise RuntimeError("EXO_CLIENT_CERT=require: could not reach the SSL context")
        log.warning("client certificate check unavailable: unexpected SSL context layout; not asking")
        return False
    lib.SSL_CTX_set_verify(ptr, 1, _ACCEPT_ANY)  # SSL_VERIFY_PEER, without FAIL_IF_NO_PEER_CERT
    return ctx.verify_mode == ssl.CERT_OPTIONAL


# ---------------------------------------------------------------- validation

def is_exo_name(name: str) -> bool:
    """mail.protection.outlook.com, *.mail.protection.outlook.com, or one label
    under it (a host name such as a tenant's MX)."""
    name = name.strip().lower().rstrip(".")
    if name in (EXO_NAME, "*." + EXO_NAME):
        return True
    if name.endswith("." + EXO_NAME):
        label = name[: -len(EXO_NAME) - 1]
        return bool(label) and "." not in label and "*" not in label
    return False


@functools.lru_cache(maxsize=1)
def default_roots() -> tuple:
    """Public roots: certifi's bundle and the system's, whichever exist."""
    from cryptography import x509
    paths = ["/etc/ssl/certs/ca-certificates.crt", ssl.get_default_verify_paths().cafile]
    try:
        import certifi
        paths.append(certifi.where())
    except ImportError:
        pass
    roots, seen = [], set()
    for p in paths:
        if not p or p in seen or not os.path.exists(p):
            continue
        seen.add(p)
        try:
            with warnings.catch_warnings():
                # Some old roots in system bundles have non-positive serials.
                warnings.simplefilter("ignore")
                roots += x509.load_pem_x509_certificates(open(p, "rb").read())
        except ValueError:
            continue
    return tuple(roots)


def _names(cert) -> list[str]:
    from cryptography import x509
    from cryptography.x509.oid import NameOID
    out = [a.value for a in cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)]
    try:
        out += cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value \
            .get_values_for_type(x509.DNSName)
    except x509.ExtensionNotFound:
        pass
    return list(dict.fromkeys(str(n).strip().lower().rstrip(".") for n in out))


def check_chain(chain_der: list[bytes], roots=None, now: datetime.datetime | None = None) -> dict:
    """Validate a client's certificate chain (leaf first, as sent) as Exchange Online's.

    status: valid, wrong-name (no Exchange Online name), untrusted (the chain
    doesn't verify for that name), none (no certificate)."""
    if not chain_der:
        return {"status": "none"}
    from cryptography import x509
    from cryptography.x509.verification import PolicyBuilder, Store, VerificationError
    certs = [x509.load_der_x509_certificate(d) for d in chain_der]
    leaf = certs[0]
    names = _names(leaf)
    out = {"subject": leaf.subject.rfc4514_string(), "issuer": leaf.issuer.rfc4514_string(),
           "names": names[:6], "name_count": len(names), "not_after": leaf.not_valid_after_utc.isoformat()}
    exo = [n for n in names if is_exo_name(n)]
    if not exo:
        return {"status": "wrong-name", **out}
    builder = PolicyBuilder().store(Store(list(roots if roots is not None else default_roots())))
    if now is not None:
        builder = builder.time(now)
    # Exchange's certificate is a TLS server certificate (serverAuth only), so
    # verify it as one, for the Exchange Online name it carries. A wildcard
    # name is checked through a host name under it.
    errors = []
    for n in sorted(set(exo), key=lambda n: (n.startswith("*"), n)):
        target = "exo-check" + n[1:] if n.startswith("*.") else n
        try:
            builder.build_server_verifier(x509.DNSName(target)).verify(leaf, certs[1:])
            return {"status": "valid", "matched": n, **out}
        except VerificationError as e:
            errors.append(str(e)[:160])
    return {"status": "untrusted", "error": errors[0], **out}


def evaluate(ssl_object, asked: bool = True) -> dict:
    """What the client presented, after a completed handshake."""
    if not asked:
        return {"status": "off"}
    if ssl_object is None:
        return {"status": "none", "tls": False}
    leaf = ssl_object.getpeercert(binary_form=True)
    if not leaf:
        return {"status": "none"}
    chain = []
    if hasattr(ssl_object, "get_unverified_chain"):  # Python 3.13 and later
        chain = [c if isinstance(c, bytes) else c.public_bytes(ssl._ssl.ENCODING_DER)
                 for c in (ssl_object.get_unverified_chain() or [])]
    if not chain or chain[0] != leaf:
        chain = [leaf] + chain
    try:
        return check_chain(chain)
    except Exception as e:  # a malformed certificate is a failed check, not a crash
        return {"status": "untrusted", "error": f"{type(e).__name__}: {str(e)[:160]}"}
