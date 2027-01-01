"""What identifies a registered draft on its way out: its reference and its content fingerprint.

A draft registered through the officer API (gateway/drafts.py) carries a visible line
"Ref D-XXXXXXXXXXXX" in its footer. The gateway takes that line out before anything else
reads the email, so the check and the fingerprint see the email as it was registered.

The fingerprint covers everything the check reads or counts: the subject, the visible text,
hidden text, each attachment and inline image (by SHA-256), remote image URLs and link
targets. Whitespace is collapsed and Unicode is NFKC-normalised, so a change in line
wrapping or transfer encoding on the way through Exchange doesn't count as a change; a
changed word, link, image or file does.

Sentence hashes let the gateway tell an added sentence from a changed one. They are salted
per registration, so the store holds no text and equal sentences in two registrations don't
share a hash.
"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import replace

from .extract import Extracted
from .normalise import sentences

# Crockford base32 without I, L, O and U: easy to read aloud and to type.
REF_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
# "Ref D-7K2Q9XHM4P3A", alone or after other footer text. "Ref:" is accepted too.
REF = re.compile(r"\bRef:?[ \t\u00a0]+(D-[0-9A-HJKMNP-TV-Z]{12})\b")


def collapse(text: str) -> str:
    """NFKC and single spaces: the form two renderings of the same words share."""
    return " ".join(unicodedata.normalize("NFKC", text or "").split())


def strip_ref(ex: Extracted) -> tuple[str | None, Extracted]:
    """(the first reference in the visible text, the email without any reference line). Several
    different references: None, so the email gets the whole check."""
    refs = set(REF.findall(ex.text or ""))
    if not refs:
        return None, ex
    text = REF.sub(" ", ex.text)
    return (refs.pop() if len(refs) == 1 else None), replace(ex, text=text)


def fingerprint(ex: Extracted) -> str:
    """SHA-256 over what the check reads, reference line already taken out (strip_ref)."""
    d = {"subject": collapse(ex.subject), "text": collapse(ex.text), "hidden": collapse(ex.hidden_text),
         "attachments": sorted(a.sha256 for a in ex.attachments), "inline_images": ex.inline_images,
         "image_urls": sorted(ex.image_urls), "link_urls": sorted(ex.link_urls)}
    return hashlib.sha256(json.dumps(d, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def sentence_hashes(text: str, salt: str) -> list[str]:
    """One salted SHA-256 per sentence of the sender's own words, in order."""
    return [hashlib.sha256(f"{salt}\x00{collapse(s)}".encode("utf-8")).hexdigest()[:32] for s in sentences(text or "")]
