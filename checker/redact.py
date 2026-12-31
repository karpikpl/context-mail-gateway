"""Redaction before any hosted model call.

The model needs the meaning of the email, not who it is about. Names, email
addresses, phone numbers and ten-digit provider numbers become tokens. The
token map stays in memory for this one check and is never logged.
"""
from __future__ import annotations

import re

_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+(\.[\w-]+)+\b")
_PHONE = re.compile(r"(?<!\w)(\+?1[ .-]?)?\(?\d{3}\)?[ .-]?\d{3}[ .-]?\d{4}(?!\w)")
_NPI = re.compile(r"\b\d{10}\b")
# A title followed by one or two capitalised words. Catches "Dr. Lee" and "Dr Ana Lee".
_TITLED = re.compile(r"\b(Dr|Doctor|Mr|Mrs|Ms|Prof)\.?\s+([A-Z][a-z'-]+(?:\s+[A-Z][a-z'-]+)?)")


def redact(text: str) -> tuple[str, dict[str, str]]:
    mapping: dict[str, str] = {}
    counters: dict[str, int] = {}

    def token(kind: str, value: str) -> str:
        for k, v in mapping.items():
            if v == value:
                return k
        counters[kind] = counters.get(kind, 0) + 1
        t = f"[{kind}{counters[kind]}]"
        mapping[t] = value
        return t

    text = _EMAIL.sub(lambda m: token("EMAIL", m.group(0)), text)
    # A bare ten-digit number first: an NPI or other ID reads as [ID], not as a phone number.
    text = _NPI.sub(lambda m: token("ID", m.group(0)), text)
    text = _PHONE.sub(lambda m: token("PHONE", m.group(0)), text)
    text = _TITLED.sub(lambda m: f"{m.group(1)}. {token('NAME', m.group(2))}", text)
    return text, mapping
