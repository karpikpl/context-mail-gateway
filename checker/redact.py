"""Redaction before any hosted model call.

The model needs the meaning of the email, not who it is about. Names, email
addresses, phone numbers and ten-digit provider numbers become tokens, and so
does a name before a clinical credential ("Nora Quillan, MD", a doctor's
signature in a quoted message). The token map stays in memory for this one
check and is never logged.
"""
from __future__ import annotations

import re

_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+(\.[\w-]+)+\b")
_PHONE = re.compile(r"(?<!\w)(\+?1[ .-]?)?\(?\d{3}\)?[ .-]?\d{3}[ .-]?\d{4}(?!\w)")
_NPI = re.compile(r"\b\d{10}\b")
# A title followed by one or two capitalised words. Catches "Dr. Lee" and "Dr Ana Lee".
_TITLED = re.compile(r"\b(Dr|Doctor|Mr|Mrs|Ms|Prof)\.?\s+([A-Z][a-z'-]+(?:\s+[A-Z][a-z'-]+)?)")
# Two or three capitalised words followed by a clinical credential: a signature such as
# "Nora Quillan, MD" or "Ana M. Reyes MD, FACR". The credential stays; the name becomes a token.
_CREDENTIAL = re.compile(r"\b([A-Z][a-z'-]+(?:\s+[A-Z]\.)?(?:\s+[A-Z][a-z'-]+){1,2})(,?\s+(?:MD|DO|NP|PA-C|RN|PharmD|PhD|DNP|MBBS|FNP)\b)")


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
    text = _CREDENTIAL.sub(lambda m: token("NAME", m.group(1)) + m.group(2), text)
    text = _TITLED.sub(lambda m: f"{m.group(1)}. {token('NAME', m.group(2))}", text)
    # A name already found (after a title or before a credential) is replaced wherever else it appears.
    for t, value in list(mapping.items()):
        if t.startswith("[NAME") and " " in value:
            text = re.sub(rf"\b{re.escape(value)}\b", t, text)
    return text, mapping
