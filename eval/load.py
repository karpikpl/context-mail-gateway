"""Throughput and cost of the check, from inside the gateway's own environment.

    LOAD_PATHS=check,smtp LOAD_LEVELS=1,5,20 LOAD_N=120 python eval/load.py

Nothing is delivered and nothing reaches Exchange. Two paths, both with the
frozen packs and their test emails (cycled to LOAD_N messages per run):

- check: `Checker.check_message` on each email, N at a time, one thread per
  message in flight. The gateway runs each check the same way, in a thread.
- smtp:  the gateway's own SMTP handler (`GatewayHandler`) on 127.0.0.1 with
  STARTTLS (a throwaway self-signed certificate), mock delivery, returns
  answered by NDR (no notice is written) and holds written to a separate blob
  container and table, LOAD_HOLD_NAME, that the run creates and deletes. N
  SMTP clients at a time, each connect, STARTTLS, send, quit. The handler's
  threads are capped at LOAD_EXECUTOR_WORKERS, the default thread pool the
  gateway gets on a 4-vCPU node: min(32, 4 + 4) = 8.

Prints one JSON line per run ("LOAD {...}"): latency end to end and of the
model call (p50, p95, max), throughput, rate-limit retries, unavailable
answers (the gateway would answer 451), tokens, cost per 1,000 emails from
eval/prices.yaml, and CPU seconds per email. No email text.
"""
from __future__ import annotations

import asyncio
import concurrent.futures as cf
import datetime as dt
import json
import os
import smtplib
import ssl
import sys
import tempfile
import threading
import time
import uuid
from email.message import EmailMessage
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "eval"))

from checker.check import Checker, load_pack  # noqa: E402
from checker.model import ModelUnavailable, client_from_env  # noqa: E402
from run import PRICES, cost_per_1000, load_emails, pct  # noqa: E402

KIND = os.environ.get("LOAD_MODEL", "decision")
PACKS = os.environ.get("LOAD_PACKS", "pharma,finance").split(",")
LEVELS = [int(x) for x in os.environ.get("LOAD_LEVELS", "1,5,20").split(",")]
PATHS = os.environ.get("LOAD_PATHS", "check,smtp").split(",")
N = int(os.environ.get("LOAD_N", "120"))
WORKERS = int(os.environ.get("LOAD_EXECUTOR_WORKERS", "8"))
HOLD_NAME = os.environ.get("LOAD_HOLD_NAME", "loadholds")
LABEL = os.environ.get("LOAD_LABEL", "")


def messages(pack: dict, tenant: str) -> list[EmailMessage]:
    rows = load_emails(pack, Path(pack["_dir"]) / "test.jsonl")
    out = []
    for i in range(N):
        r = rows[i % len(rows)]
        m = EmailMessage()
        m["From"], m["To"], m["Subject"] = "rep@load.example", "doctor@clinic.example", r["subject"]
        m["Message-ID"] = f"<load-{r['id']}-{i}@load.example>"
        m["X-MS-Exchange-CrossTenant-Id"] = tenant
        m.set_content(r["body"])
        out.append(m)
    return out


def steady_rate(results: list[dict]) -> float | None:
    """Emails a second between the 10th and the 90th percent of completions:
    leaves out the start and a slow last call or two, which set the wall time."""
    done = sorted(r["done"] for r in results if "done" in r)
    if len(done) < 10:
        return None
    lo, hi = int(len(done) * 0.1), int(len(done) * 0.9)
    return round((hi - lo) / (done[hi] - done[lo]), 2) if done[hi] > done[lo] else None


def summary(path: str, pack: str, level: int, results: list[dict], wall: float, cpu: float, extra: dict) -> dict:
    e2e = [r["e2e_ms"] for r in results if r["ok"]]
    model = [r["call_ms"] for r in results if r.get("call_ms")]
    usages = [r["usage"] for r in results if r.get("usage")]
    routes: dict[str, int] = {}
    for r in results:
        routes[r["route"]] = routes.get(r["route"], 0) + 1
    tokens = [u.get("input_tokens", 0) + u.get("output_tokens", 0) for u in usages]
    return {
        "label": LABEL, "path": path, "pack": pack, "level": level, "n": len(results),
        "model": next((r["model"] for r in results if r.get("model")), KIND),
        "wall_s": round(wall, 2), "per_second": round(len(results) / wall, 2) if wall else None,
        "steady_per_second": steady_rate(results),
        "e2e_ms": {"p50": pct(e2e, 0.5), "p95": pct(e2e, 0.95), "max": round(max(e2e), 1) if e2e else None},
        "model_ms": {"p50": pct(model, 0.5), "p95": pct(model, 0.95), "max": round(max(model), 1) if model else None},
        "model_calls_over_5s": sum(m > 5000 for m in model),
        "rate_limit_retries": sum(r.get("retries", 0) for r in results),
        "emails_with_retries": sum(bool(r.get("retries")) for r in results),
        "unavailable": sum(not r["ok"] for r in results),
        "model_calls": len(usages),
        "tokens_per_called_email": round(sum(tokens) / len(tokens), 1) if tokens else None,
        "input_tokens": sum(u.get("input_tokens", 0) for u in usages),
        "output_tokens": sum(u.get("output_tokens", 0) for u in usages),
        "cost_per_1000_emails_usd": cost_per_1000(KIND, usages, len(results)),
        "cpu_ms_per_email": round(cpu / len(results) * 1000, 1) if results else None,
        "routes": routes, **extra,
    }


# ------------------------------------------------------------------ check path

def run_check(pack_name: str, level: int, msgs: list[EmailMessage]) -> dict:
    checker = Checker(client=client_from_env(KIND), pack=load_pack(pack_name))

    def one(m: EmailMessage) -> dict:
        t0 = time.monotonic()
        try:
            v = checker.check_message(m)
        except ModelUnavailable as e:
            return {"ok": False, "route": "unavailable", "e2e_ms": (time.monotonic() - t0) * 1000,
                    "retries": getattr(getattr(getattr(checker.client, "http", None), "_local", None), "retries", 0),
                    "error": str(e)[:120]}
        u = v.usage or {}
        return {"ok": True, "route": v.route, "e2e_ms": (time.monotonic() - t0) * 1000, "model": v.model,
                "call_ms": u.get("call_ms") if v.model_called else None,
                "retries": u.get("rate_limit_retries", 0), "usage": u if v.model_called else None}

    one(msgs[0])  # warm: token, connection, imports. Not counted.
    cpu0, t0 = time.process_time(), time.monotonic()
    with cf.ThreadPoolExecutor(max_workers=level) as ex:
        results = list(ex.map(lambda m: {**one(m), "done": time.monotonic()}, msgs))
    return summary("check", pack_name, level, results, time.monotonic() - t0, time.process_time() - cpu0, {})


# ------------------------------------------------------------------- smtp path

def self_signed() -> tuple[str, str]:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "load.invalid")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now)
            .not_valid_after(now + dt.timedelta(days=1)).sign(key, hashes.SHA256()))
    d = tempfile.mkdtemp()
    cp, kp = os.path.join(d, "c.pem"), os.path.join(d, "k.pem")
    Path(cp).write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    Path(kp).write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    return cp, kp


def hold_store():
    """A separate container and table, never the gateway's own `holds`."""
    from gateway.holds import AzureHoldStore, MemoryHoldStore
    url = os.environ.get("HOLD_BLOB_URL")
    if not url:
        return MemoryHoldStore(), "memory", None
    store = AzureHoldStore(url, os.environ.get("HOLD_TABLE_URL"), name=HOLD_NAME)
    try:
        store.container.create_container()
        store.table.create_table()
    except Exception as e:
        print(f"LOAD-NOTE hold store {HOLD_NAME} not created ({type(e).__name__}); holds in memory", flush=True)
        return MemoryHoldStore(), "memory", None

    def cleanup():
        for f in (store.container.delete_container, store.table.delete_table):
            try:
                f()
            except Exception as e:
                print(f"LOAD-NOTE cleanup failed: {type(e).__name__}: {e}", flush=True)
    return store, f"azure blob and table '{HOLD_NAME}'", cleanup


def run_smtp(pack_name: str, level: int, msgs: list[EmailMessage], tenant: str, store, store_kind: str,
             tls: tuple[str, str]) -> dict:
    from aiosmtpd.controller import Controller

    from gateway.delivery import MockDelivery
    from gateway.server import GatewayHandler, _tls_context

    checker = Checker(client=client_from_env(KIND), pack=load_pack(pack_name))
    handler = GatewayHandler(checker, MockDelivery(), store, check_timeout=30.0, allowed_tenant=tenant, notices=None)
    port = 2600 + level
    ctl = Controller(handler, hostname="127.0.0.1", port=port, server_hostname="load.invalid",
                     tls_context=_tls_context(*tls), require_starttls=True)
    ctl.start()
    ctl.loop.call_soon_threadsafe(ctl.loop.set_default_executor, cf.ThreadPoolExecutor(max_workers=WORKERS))
    time.sleep(0.2)
    client_ctx = ssl.create_default_context()
    client_ctx.check_hostname, client_ctx.verify_mode = False, ssl.CERT_NONE

    def one(m: EmailMessage) -> dict:
        t0 = time.monotonic()
        try:
            with smtplib.SMTP("127.0.0.1", port, timeout=60) as s:
                s.starttls(context=client_ctx)
                s.ehlo()
                s.send_message(m)
                code = 250
        except smtplib.SMTPDataError as e:
            code = e.smtp_code
        except Exception as e:
            return {"ok": False, "route": f"client error {type(e).__name__}", "e2e_ms": (time.monotonic() - t0) * 1000}
        e2e = (time.monotonic() - t0) * 1000
        rec = next((r for r in reversed(handler.records) if r.get("message_id") == m["Message-ID"]), None)
        if rec is None:
            return {"ok": False, "route": f"smtp {code}", "e2e_ms": e2e}
        u = rec.get("usage") or {}
        return {"ok": True, "route": f"{rec['route']} ({code})", "e2e_ms": e2e, "model": rec.get("model"),
                "call_ms": u.get("call_ms") if rec.get("model_called") else None,
                "retries": u.get("rate_limit_retries", 0), "usage": u if rec.get("model_called") else None}

    try:
        warm = msgs[0]
        del warm["Message-ID"]
        warm["Message-ID"] = f"<warm-{uuid.uuid4()}@load.example>"
        one(warm)
        handler.records.clear()
        cpu0, t0 = time.process_time(), time.monotonic()
        with cf.ThreadPoolExecutor(max_workers=level) as ex:
            results = list(ex.map(lambda m: {**one(m), "done": time.monotonic()}, msgs[1:] + [msgs[0]]))
        wall, cpu = time.monotonic() - t0, time.process_time() - cpu0
    finally:
        ctl.stop()
    return summary("smtp", pack_name, level, results, wall, cpu,
                   {"holds": store_kind, "executor_workers": WORKERS, "delivered_to_mock": len(handler.delivery.sent)})


def cpu_limit() -> str:
    try:
        return Path("/sys/fs/cgroup/cpu.max").read_text().strip()
    except OSError:
        return "unknown"


def main() -> None:
    tenant = str(uuid.uuid4())  # a random tenant ID: the handler's tenant check runs, no real ID needed
    print("LOAD-ENV " + json.dumps({"label": LABEL, "os_cpu_count": os.cpu_count(), "cgroup_cpu_max": cpu_limit(),
                                    "python": sys.version.split()[0], "model": KIND, "levels": LEVELS, "n": N,
                                    "price_per_1m_input": PRICES.get(KIND, {}).get("input"),
                                    "started": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}),
          flush=True)
    store, store_kind, cleanup = (None, None, None)
    tls = self_signed() if "smtp" in PATHS else None
    try:
        if "smtp" in PATHS:
            store, store_kind, cleanup = hold_store()
        for pack_name in PACKS:
            msgs = messages(load_pack(pack_name), tenant)
            for level in LEVELS:
                if "check" in PATHS:
                    print("LOAD " + json.dumps(run_check(pack_name, level, msgs)), flush=True)
                if "smtp" in PATHS:
                    print("LOAD " + json.dumps(run_smtp(pack_name, level, msgs, tenant, store, store_kind, tls)),
                          flush=True)
    finally:
        if cleanup:
            cleanup()
    print("LOAD-DONE", flush=True)


if __name__ == "__main__":
    main()
