"""Print exactly what the model receives for an email, and the token map.

    python -m checker.show_model_input message.eml                     # the public pharma pack
    python -m checker.show_model_input message.eml --pack finance      # a pack name, folder or oci:// reference
    python -m checker.show_model_input message.eml --request decision  # the whole request body

It runs the gateway's own steps before the model call, the same code the
gateway runs: the visible text, approved-text masking, the defences, stage 0
and redaction. No model is called and nothing leaves the machine. The token
map is printed so you can check it; the gateway keeps it in memory for one
check and never sends or logs it.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from email import message_from_bytes, policy
from pathlib import Path

from .check import Checker, load_pack
from .extract import extract
from .model import MockDecisionClient, chat_request, decision_request, openai_decisions_request

REQUESTS = {"decision": decision_request, "chat": chat_request, "openai-decisions": openai_decisions_request}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m checker.show_model_input", description=__doc__.split("\n\n")[0])
    ap.add_argument("eml", type=Path, help="an email as a .eml file")
    ap.add_argument("--pack", default=os.environ.get("PACK", "pharma"))
    ap.add_argument("--request", choices=sorted(REQUESTS), help="print the whole request body for this model kind")
    a = ap.parse_args(argv)

    msg = message_from_bytes(a.eml.read_bytes(), policy=policy.default)
    checker = Checker(client=MockDecisionClient(), pack=load_pack(a.pack))
    ex = extract(msg, visible_html="visible_html" in checker.defences,
                 read_attachments="attachments" in checker.defences)
    text, mapping, signals = checker.model_input(ex)
    v = checker._check(ex)   # stage 0 decides whether the model is called at all; the mock answers offline
    if v.model_state != text:
        raise SystemExit("internal error: the check's model input differs from model_input()")

    pack = checker.pack
    if a.request:
        body = REQUESTS[a.request](text, pack, "<deployment>")
        print(json.dumps(body, indent=2, ensure_ascii=False))
        return 0
    print(f"What the model reads (pack {pack.get('pack', a.pack)} {pack.get('version', '')}):")
    print("-" * 72)
    print(text)
    print("-" * 72)
    if not v.model_called:
        print("Stage 0 holds or returns this email, so the model is not called at all.")
    elif len(checker._chunks(text)) > 1:
        print(f"Sent in {len(checker._chunks(text))} pieces, each with the pack's questions.")
    print("Tokens (kept in memory for this check only, never sent or logged):")
    for t, value in mapping.items():
        print(f"  {t:<9} {value}")
    if not mapping:
        print("  none")
    print(f"Signals: {', '.join(signals) or 'none'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
