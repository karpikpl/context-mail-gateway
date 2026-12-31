"""Redaction before any hosted model call.

The model needs the meaning of the email, not who it is about. Email
addresses, phone numbers, ten-digit provider numbers and names become tokens.
The token map stays in memory for this one check and is never logged.

Names, without any outside service, from four places:

- a title and one or two capitalised words ("Dr. Ana Moss");
- the display names in the From, To, Cc and Reply-To headers, and each part
  of them, wherever they appear in the subject or body;
- the name after a greeting ("Hi Ana,", "Hey Dr. Moss,", "Dear Ana and Sam,");
- the name line of a signature: the rest of a sign-off line ("Thanks, Sam")
  or the first line after it ("Best regards," then "Sam Rivera"); and a last
  line that is only one to three capitalised words that are not common
  words ("Sam" alone at the end, a signature with no sign-off);
- any capitalised common first name, anywhere ("now that Maria has left"),
  with the capitalised word after it when that is not a common word
  ("Maria Lopez"). The names are the US Social Security Administration's top
  1,000 for any year from 1900 to 2008 (data/first_names.txt).

A name found once is replaced everywhere, and all parts of one person's name
share one token. A first name that is also a common English word ("Will",
"Mark", "Rose", "May"; data/common_words.txt, SCOWL sizes 10 and 20, and the
months) is replaced only right after a greeting or a sign-off, never on its
own. What is not caught: a name that is not a common first name and has none
of these cues, and a first name that is also a common word, used on its own.

`redact(text)` with no names is the reviewer's redaction (titles, addresses,
phones, IDs). The model's input uses `redact(text, names=names_in(...))`.
"""
from __future__ import annotations

import re
from email.utils import getaddresses
from functools import lru_cache
from pathlib import Path

from .normalise import COMMON_EN

_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+(\.[\w-]+)+\b")
_PHONE = re.compile(r"(?<!\w)(\+?1[ .-]?)?\(?\d{3}\)?[ .-]?\d{3}[ .-]?\d{4}(?!\w)")
_NPI = re.compile(r"\b\d{10}\b")
# A title followed by one or two capitalised words. Catches "Dr. Lee" and "Dr Ana Lee".
_TITLED = re.compile(r"\b(Dr|Doctor|Mr|Mrs|Ms|Prof)\.?\s+([A-Z][a-z'-]+(?:\s+[A-Z][a-z'-]+)?)")


_TITLES = r"(?:Dr|Doctor|Mr|Mrs|Ms|Miss|Mx|Prof|Professor)"
_WORD = r"[A-Z][\w'\u2019-]*"
_PERSON = rf"{_WORD}(?:[ \t]+{_WORD}){{0,2}}"
_GREETING = re.compile(
    r"(?m)^[ \t>]*(?i:hi|hey|hello|hiya|dear|good morning|good afternoon|good evening|morning|afternoon)"
    rf"[ \t,]+(?:{_TITLES}\.?[ \t]+)?(?P<names>{_PERSON}(?:(?:[ \t]*,[ \t]*|[ \t]+(?:and|&)[ \t]+)"
    rf"(?:{_TITLES}\.?[ \t]+)?{_PERSON})*)(?=[ \t]*(?:[,!:;.]|$))")
_SIGNOFFS = (r"best regards|kind regards|warm regards|warmest regards|with regards|regards|best wishes|all the best|"
             r"many thanks|thanks so much|thanks again|thank you|thanks|cheers|sincerely|yours sincerely|"
             r"yours truly|respectfully|talk soon|speak soon|take care|best")
_SIGNOFF = re.compile(rf"(?m)^[ \t>]*(?i:{_SIGNOFFS})[ \t]*[,.!]*[ \t]*(?P<rest>[^\n]*)$")
_SIG_DASH = re.compile(r"(?m)^[ \t]*--[ \t]*$")
_NAME_LINE = re.compile(rf"^[-\u2013\u2014~ \t]*(?P<name>{_WORD}(?:[ \t]+(?:{_WORD}|[A-Z]\.)){{0,3}})[ \t]*(?:,.*)?$")
# Words after a greeting or a sign-off that are not a person.
_NOT_NAMES = frozenset("""
all team everyone everybody there folks guys both again doctor nurse nurses colleagues friends sir madam
compliance office staff and the a this that thanks thank regards best you your our we i
cheers sincerely respectfully yours truly wishes kind warm warmest many again talk speak soon take care
""".split())
_COMMON = COMMON_EN | frozenset("""
will may june april august grant bill mark rose hope joy faith art ray dean frank sue pat jack page hunter
chase rich guy max sky summer winter autumn dawn eve rob gene earl wade cole reed lane
""".split())


_DATA = Path(__file__).resolve().parent / "data"
_MONTHS = frozenset("january february march april may june july august september october november december".split())


def _words(name: str) -> frozenset[str]:
    return frozenset(w.strip() for w in (_DATA / name).read_text().splitlines() if w.strip() and not w.startswith("#"))


@lru_cache(maxsize=1)
def _lists() -> tuple[frozenset[str], frozenset[str]]:
    """(common first names, common words); a first name in the second set is a word first."""
    common = _words("common_words.txt") | _COMMON | _MONTHS
    return _words("first_names.txt"), common


def _is_first_name(word: str) -> bool:
    names, common = _lists()
    return word.lower() in names and word.lower() not in common


_CAPWORD = re.compile(r"(?<![\w@./\[-])[A-Z][a-z]+(?![\w@-])")


def _redact_first_names(text: str, token) -> str:
    """A capitalised common first name, with the next capitalised word when that is not a common word."""
    _names, common = _lists()
    out, last = [], 0
    for m in _CAPWORD.finditer(text):
        if m.start() < last or not _is_first_name(m.group(0)):
            continue
        end = m.end()
        nxt = re.match(r"[ \t]+([A-Z][a-z'\u2019-]+)(?![\w@-])", text[end:])
        if nxt and (nxt.group(1).lower() not in common or _is_first_name(nxt.group(1))):
            end += nxt.end()
        out += [text[last:m.start()], token("NAME", text[m.start():end])]
        last = end
    return "".join(out + [text[last:]])


def _clean(name: str) -> str:
    name = re.sub(rf"^{_TITLES}\.?\s+", "", name.strip())
    if "," in name:                        # "Moss, Ana" or "Ana Moss, MD"
        a, b = [x.strip() for x in name.split(",", 1)]
        name = f"{b} {a}" if b and " " not in a and b[:1].isupper() and len(b) > 3 else a
    return " ".join(w for w in name.split() if len(w.rstrip(".")) > 1)


def _person(name: str) -> str | None:
    name = _clean(name)
    words = name.split()
    if not words or words[0].lower() in _NOT_NAMES or any(c.isdigit() for c in name):
        return None
    return name


def header_names(headers) -> list[str]:
    """Display names from From, To, Cc and Reply-To. `headers` is a message or a dict of header values."""
    values = []
    for h in ("From", "To", "Cc", "Reply-To"):
        v = headers.get_all(h, []) if hasattr(headers, "get_all") else [headers.get(h, "")]
        values += [str(x) for x in v if x]
    out = []
    for display, _addr in getaddresses(values):
        n = _person(display) if display else None
        if n and n not in out:
            out.append(n)
    return out


def names_in(text: str, headers: list[str] | None = None) -> list[str]:
    """Every name the model must not see: header names, then greeting and signature names.
    `text` keeps its line breaks (the subject on the first line, then the body)."""
    found: list[str] = list(headers or [])

    def add(n: str | None) -> None:
        # A name already covered by a longer one ("Ana" in "Ana Moss") adds nothing.
        if n and n not in found and not all(any(w in f.split() for f in found) for w in n.split()):
            found.append(n)

    for m in _GREETING.finditer(text):
        for part in re.split(r"[ \t]*,[ \t]*|[ \t]+(?:and|&)[ \t]+", m.group("names")):
            add(_person(part))
    lines = text.splitlines()
    starts = {i for i, line in enumerate(lines) if _SIGNOFF.match(line) or _SIG_DASH.match(line)}
    for i in sorted(starts):
        rest = (_SIGNOFF.match(lines[i]).group("rest") if _SIGNOFF.match(lines[i]) else "").strip()
        candidates = [rest] if rest else [x for x in lines[i + 1:i + 3] if x.strip()][:1]
        for c in candidates:
            m = _NAME_LINE.match(c.strip())
            if m:
                add(_person(m.group("name")))
    # A signature with no sign-off: the last line, when it is only a short name.
    last = next((x.strip() for x in reversed(lines) if x.strip()), "")
    if len(lines) > 1 and re.fullmatch(rf"[-\u2013\u2014~ ]*{_WORD}(?:[ \t]+{_WORD}){{0,2}}", last):
        words = last.strip("-\u2013\u2014~ ").split()
        if not any(w.lower() in _COMMON or w.lower() in _NOT_NAMES for w in words):
            add(_person(" ".join(words)))
    return found


def redact(text: str, names: list[str] | None = None) -> tuple[str, dict[str, str]]:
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
    text = _PHONE.sub(lambda m: token("PHONE", m.group(0)), text)
    text = _NPI.sub(lambda m: token("ID", m.group(0)), text)
    if names is not None:
        text = _redact_names(text, names, token)
        text = _redact_first_names(text, token)
    text = _TITLED.sub(lambda m: f"{m.group(1)}. {token('NAME', m.group(2))}", text)
    if names is not None:
        text, mapping = _in_reading_order(text, mapping)
    return text, mapping


def _in_reading_order(text: str, mapping: dict[str, str]) -> tuple[str, dict[str, str]]:
    """Number the tokens of each kind in the order they appear: the first name read is [NAME1]."""
    seen: list[str] = []
    for t in re.findall(r"\[[A-Z]+\d+\]", text):
        if t in mapping and t not in seen:
            seen.append(t)
    counters: dict[str, int] = {}
    rename = {}
    for t in seen:
        kind = re.match(r"\[([A-Z]+)", t).group(1)
        counters[kind] = counters.get(kind, 0) + 1
        rename[t] = f"[{kind}{counters[kind]}]"
    text = re.sub(r"\[[A-Z]+\d+\]", lambda m: rename.get(m.group(0), m.group(0)), text)
    return text, {rename[t]: mapping[t] for t in seen}


def _redact_names(text: str, names: list[str], token) -> str:
    """Each person's full name and its parts become that person's token, wherever they appear."""
    forms: dict[str, str] = {}      # a written form -> the person's full name
    context_only: set[str] = set()  # common-word parts: only after a greeting or a sign-off
    for full in names:
        parts = full.split()
        for form in [full, *([" ".join(parts[:2]), " ".join(parts[-2:])] if len(parts) > 2 else []), *parts]:
            if len(form) < 2 or form in forms:
                continue
            forms[form] = full
            if " " not in form and form.lower() in _COMMON:
                context_only.add(form)
    for form in sorted(forms, key=len, reverse=True):
        def to_token(m: re.Match, form=form) -> str:   # a token only for a name that is in the text
            return m.group(0)[: -len(form)] + token("NAME", forms[form])
        if form in context_only:
            pat = rf"(?i:\b(?:hi|hey|hello|hiya|dear|{_SIGNOFFS})\b[ \t]*[,.!]*[ \t]+)(?-i:{re.escape(form)})(?![\w-])"
        else:
            pat = rf"(?<![\w@.-]){re.escape(form)}(?![\w-])"
        text = re.sub(pat, to_token, text)
    return text
