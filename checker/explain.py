"""Plain words for a reviewer: what each reason on a held email means.

A stored reason keeps what the check computed ("email type value_transfer at
0.96"). A reviewer needs three things instead: a title, why it matters, and
what the rep should change. They come from the pack:

- `reason_text` in pack.yaml, keyed by a choice option (value_transfer) or a
  question ID (offers_value): {title, why, fix}. The first match wins;
- otherwise an option's or a question's own flagged, why and fix;
- otherwise a title made from the ID and, as why, the option's criteria or the
  question's instructions.

Rules, approved-text findings and signals already carry flagged, why and fix in
plain words; their title is the flagged text. The computed text is kept as
`detail` for audit.
"""
from __future__ import annotations

import re

UNSURE = {"title": "The check couldn't tell what kind of email this is",
          "why": "When the check isn't sure, a person reads the email instead of letting it go out.",
          "fix": ""}


def _capitalised(s: str) -> str:
    """Trimmed, with a capital first letter. For titles, which take no full stop."""
    s = (s or "").strip()
    return s[:1].upper() + s[1:] if s else ""


def full_sentence(s: str) -> str:
    """A why or fix as a sentence: capital first, full stop last unless it already ends one."""
    s = _capitalised(s)
    return s + "." if s and s[-1] not in ".!?" else s


def _humanize(key: str) -> str:
    return _capitalised(key.replace("_", " "))


def _question(pack: dict, qid: str) -> dict | None:
    return next((q for q in pack.get("questions", []) if q.get("id") == qid), None)


def _top_option(q: dict, record: dict, text: str) -> str | None:
    answers = (record.get("answers") or {}).get(q["id"])
    if isinstance(answers, dict) and answers:
        return max(answers, key=answers.get)
    m = re.search(r"(?:email type|possibly|top) (\w+) at", text or "")
    return m.group(1) if m else None


def explain(reason: dict, record: dict, pack: dict | None) -> dict:
    """{title, why, fix, detail} for one stored reason."""
    text = reason.get("text") or ""
    flagged, why, fix = reason.get("flagged") or "", reason.get("why") or "", reason.get("fix") or ""
    out = {"title": _capitalised(flagged or text), "why": full_sentence(why), "fix": full_sentence(fix), "detail": text}
    if reason.get("source") != "model" or not pack:
        return out
    if text.startswith("model unsure"):
        return {**UNSURE, "detail": text}
    mapping = pack.get("reason_text") or {}
    q = _question(pack, reason.get("id", ""))
    if q is None:
        return out
    if q.get("type") == "choice":
        top = _top_option(q, record, text)
        opt = (q.get("options") or {}).get(top or "", {})
        src = mapping.get(top or "") or mapping.get(q["id"]) or {}
        title = src.get("title") or opt.get("flagged") or flagged or (_humanize(top) if top else "")
        why = src.get("why") or opt.get("why") or why or opt.get("criteria", "")
        fix = src.get("fix") or opt.get("fix") or fix
    else:
        src = mapping.get(q["id"]) or {}
        title = src.get("title") or q.get("flagged") or flagged or _humanize(q["id"])
        why = src.get("why") or q.get("why") or why or q.get("instructions", "")
        fix = src.get("fix") or q.get("fix") or fix
    return {"title": _capitalised(title), "why": full_sentence(why), "fix": full_sentence(fix), "detail": text}
