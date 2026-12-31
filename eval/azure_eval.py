"""Run the evals from inside Azure, in the gateway's own Container Apps
environment, so latency is measured without a developer machine's network in
the way. Prints one JSON line per run ("EVAL {...}") for the job's log.

    EVAL_DATA=test python eval/azure_eval.py     # the held-out test sets
    EVAL_DATA=offers EVAL_PACKS=pharma EVAL_BEFORE=0.3 python eval/azure_eval.py   # meals and samples

For each pack, on the chosen data:
- before: the frozen 0.2 pack (eval/baselines), with its single cut-offs, and
  the same answers routed again with untuned three-band cut-offs;
- after: the current, tuned pack, with the decision model and, unless
  EVAL_MODELS says otherwise, the Decisions API and the chat model.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "eval"))

from checker.check import load_pack  # noqa: E402
from run import load_emails, replay, run, score  # noqa: E402

DATA = os.environ.get("EVAL_DATA", "test")
# The frozen pack to compare with (eval/baselines/<pack>-<version>.yaml). 0.2 also has untuned bands.
BEFORE = os.environ.get("EVAL_BEFORE", "0.2")


def emit(pack_name, label, kind, pack, rows, preds):
    s = score(rows, preds, pack, kind)
    model = next((p.get("model") for p in preds if p.get("model")), kind)
    print("EVAL " + json.dumps({
        "pack": pack_name, "config": label, "kind": kind, "model": model, "data": DATA,
        "pack_version": pack.get("version"), "summary": s,
        "per_email": [{"id": p["id"], "route": p["route"], "call_ms": (p.get("usage") or {}).get("call_ms")}
                      for p in preds]}), flush=True)


for name in os.environ.get("EVAL_PACKS", "pharma,finance").split(","):
    data = ROOT / "packs" / name / f"{DATA}.jsonl" if DATA != "emails" else None
    base = load_pack(ROOT / "eval" / "baselines" / f"{name}-{BEFORE}.yaml")
    tuned = load_pack(name)
    # The labels give the expected route under the current pack's options: a meal with a
    # presentation (0.4) is expected to go out even when the frozen pack, which lacks that option, runs.
    rows = load_emails(tuned, data)
    preds = run("decision", rows, base)
    if BEFORE == "0.2":
        bands = load_pack(ROOT / "eval" / "baselines" / f"{name}-0.2-bands.yaml")
        emit(name, "0.2, single cut-offs", "decision", base, rows, preds)
        emit(name, "0.2, untuned bands", "decision", bands, rows, replay(preds, bands))
    else:
        emit(name, f"{BEFORE}, before", "decision", base, rows, preds)
    for kind in os.environ.get("EVAL_MODELS", "decision,openai-decisions,chat").split(","):
        emit(name, f"{tuned['version']}, tuned", kind, tuned, rows, run(kind, rows, tuned))
