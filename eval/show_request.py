"""Write the exact request bodies the checker sends, for each pack and model.

    uv run python eval/show_request.py     # writes docs/requests/*.json

The email in each request is one synthetic eval email after approved-text
masking and redaction, as the model would receive it.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "eval"))

from checker import approved, redact  # noqa: E402
from checker.check import ALL_DEFENCES, load_pack, pack_blocks  # noqa: E402
from checker.model import chat_request, decision_request, openai_decisions_request  # noqa: E402
from checker.normalise import reveal  # noqa: E402
from run import load_emails  # noqa: E402

EXAMPLES = {"pharma": "E07", "finance": "F43"}


def main() -> None:
    out = ROOT / "docs" / "requests"
    out.mkdir(parents=True, exist_ok=True)
    for name, eid in EXAMPLES.items():
        pack = load_pack(name)
        r = next(x for x in load_emails(pack) if x["id"] == eid)
        masked = approved.check(f"{r['subject']}\n{r['body']}", pack_blocks(pack)).masked_text
        state, _ = reveal(masked, ALL_DEFENCES)
        state, _ = redact.redact(state)
        bodies = {
            "decision": ("POST {endpoint}/providers/microsoft/v1/systemone", decision_request(state, pack, "<decision-deployment>")),
            "openai-decisions": ("POST {endpoint}/openai/v1/decisions", openai_decisions_request(state, pack, "<gpt-6-luna-deployment>")),
            "chat": ("POST {endpoint}/openai/v1/chat/completions", chat_request(state, pack, "<gpt-6-luna-deployment>")),
        }
        for kind, (url, body) in bodies.items():
            (out / f"{name}-{kind}.json").write_text(json.dumps({"_request": url, **body}, indent=2, ensure_ascii=False) + "\n")
        print(name, eid, "->", ", ".join(f"{name}-{k}.json" for k in bodies))


if __name__ == "__main__":
    main()
