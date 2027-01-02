"""Text normalisation shared by every match, and the defences that undo tricks.

Two jobs:

1. `normalise` makes approved text comparable. Mail clients change invisible
   things: smart quotes, dash types, non-breaking spaces, zero-width
   characters, line wrapping, list bullets. Those are not edits, so we undo
   them. Case and words are left alone, because a changed word is an edit.

2. `reveal` undoes tricks a sender can use to hide words from a check:
   encodings (base64, quoted-printable, ROT13), look-alike letters, leetspeak,
   invisible characters and words broken across lines. Each trick it undoes
   is reported as a signal, because ordinary business email doesn't need
   any of them. Each defence can be switched off, so the adversarial eval can
   measure before and after.
"""
from __future__ import annotations

import base64
import binascii
import codecs
import quopri
import re
import unicodedata
from email.header import decode_header, make_header

_QUOTES = {"\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'",
           "\u201c": '"', "\u201d": '"', "\u201e": '"', "\u2032": "'", "\u2033": '"'}
_DASHES = {c: "-" for c in "\u2010\u2011\u2012\u2013\u2014\u2015\u2212"}
_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff\u00ad"))
_TABLE = str.maketrans({**_QUOTES, **_DASHES})
_SPACE = re.compile(r"\s+")
# List bullets are formatting. Outlook turns a pasted "• item" into an HTML list, so the
# recipient's text has no bullet character while the approved text does; a plain-text
# version can carry "*" or "-" instead. A bullet character standing on its own between
# spaces goes anywhere in a line; "*" and "-" only at the start of a line and followed by
# a space, so a hyphen inside a word, a range or a negative number stays.
_BULLETS = "\u25cf\u2022\u25aa\u25e6\u2023\u2219"
_LEAD_BULLET = re.compile(rf"(?m)^[ \t]*[*\-{_BULLETS}][ \t]+")
_LONE_BULLET = re.compile(rf"(?<!\S)[{_BULLETS}](?!\S)")
_TOKEN = re.compile(r"[a-z0-9]+")


def normalise(text: str) -> str:
    text = unicodedata.normalize("NFC", text).translate(_ZERO_WIDTH).translate(_TABLE)
    text = _LONE_BULLET.sub(" ", _LEAD_BULLET.sub("", text))
    return _SPACE.sub(" ", text).strip()


def tokens(text: str) -> set[str]:
    return set(_TOKEN.findall(normalise(text).lower()))


def jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


# Abbreviations that end in a full stop without ending the sentence.
_ABBREV = re.compile(r"\b(?:Dr|Mr|Mrs|Ms|Prof|St|vs|e\.g|i\.e|approx|No)\.$", re.I)


def sentences(text: str) -> list[str]:
    """Rule-based split on line breaks and . ! ? followed by a space."""
    out: list[str] = []
    for line in re.split(r"[\r\n]+", text):
        buf = ""
        for part in re.split(r"(?<=[.!?])\s+", line.strip()):
            buf = f"{buf} {part}".strip() if buf else part
            if not _ABBREV.search(buf):
                out.append(buf)
                buf = ""
        if buf:
            out.append(buf)
    return [s for s in out if any(c.isalnum() for c in s)]


# ---------------------------------------------------------------- defences

TEXT_DEFENCES = ("invisible", "homoglyph", "leet", "base64", "qp", "rot13", "dehyphenate")

# Invisible code points beyond the basic zero-width set: invisible operators,
# the Mongolian vowel separator, combining grapheme joiner, Hangul fillers,
# bidi controls and the Unicode tag block, which can carry whole hidden strings.
_INVISIBLE = re.compile("[\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\u180e\u034f"
                        "\u115f\u1160\u3164\ufeff\u00ad\U000e0000-\U000e007f]")

# Cyrillic and Greek letters that look like Latin ones. A small, explicit
# subset of the Unicode confusables list: the letters that make English words.
_CONFUSABLES = str.maketrans({
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "у": "y", "х": "x", "і": "i", "ј": "j",
    "ѕ": "s", "ԁ": "d", "ɡ": "g", "һ": "h", "ӏ": "l", "ԛ": "q", "ԝ": "w", "ո": "n",
    "А": "A", "В": "B", "Е": "E", "К": "K", "М": "M", "Н": "H", "О": "O", "Р": "P", "С": "C",
    "Т": "T", "У": "Y", "Х": "X", "І": "I", "Ј": "J", "Ѕ": "S",
    "α": "a", "ο": "o", "ρ": "p", "ε": "e", "ι": "i", "κ": "k", "ν": "v", "τ": "t", "υ": "u",
    "Α": "A", "Β": "B", "Ε": "E", "Ζ": "Z", "Η": "H", "Ι": "I", "Κ": "K", "Μ": "M", "Ν": "N",
    "Ο": "O", "Ρ": "P", "Τ": "T", "Υ": "Y", "Χ": "X",
    "ı": "i", "ɑ": "a", "ɩ": "i", "ʏ": "y",   # Latin letters that look like other Latin ones
})
_CONFUSABLE_CHARS = {chr(k) for k in _CONFUSABLES}

_LEET = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t",
                       "@": "a", "$": "s", "!": "i", "|": "l"})
_LEET_CHARS = set("013457@$!|")
_WORDLIKE = re.compile(r"[^\s\[\]<>()\"',.;:?]+")
_ID_LIKE = re.compile(r"^[A-Z]{1,5}(-[A-Z0-9]+)+$")

_B64 = re.compile(r"(?<![A-Za-z0-9+/=_-])[A-Za-z0-9+/_-]{16,}={0,2}(?![A-Za-z0-9+/=_-])")
_ENCODED_WORD = re.compile(r"=\?[\w-]+\?[bBqQ]\?[^?\s]+\?=")
_QP_HINT = re.compile(r"(=[0-9A-F]{2}){2,}|=\r?\n")
# A hyphen at a line break. Approved-text matching has already folded line
# breaks into spaces, so "guaran- teed" counts too, when a lowercase letter follows.
_HYPHEN_BREAK = re.compile(r"(\w)-(?:[ \t]*\r?\n[ \t]*| )([a-z])")
# Letters written one by one so a word rule or a reader can't see the word: "b e t t e r",
# "b.e.t.t.e.r", "b-e-t-t-e-r", "b . e . t . t", "b_e_t_t", "b•e•t•t", "b 3 t t 3 r". Four or more
# single characters with the same kind of gap between them, at least three of them letters; never
# across a line break, never inside an address, a path or an ID.
_GAP = r"(?:[ \t]*[.\-_*\u00b7\u2022~][ \t]*|[ \t]+)"
_SPACED = re.compile(rf"(?<![\w@./\\-])[A-Za-z013457](?:{_GAP}[A-Za-z013457]){{3,}}(?![\w@])")
_GAP_RE = re.compile(_GAP)


def _join_spaced(m: re.Match) -> str:
    s = m.group(0)
    gaps = {g.strip() or " " for g in _GAP_RE.findall(s)}
    chars = _GAP_RE.sub("", s)
    if len(gaps) > 1 or sum(c.isalpha() for c in chars) < 3:
        return s   # mixed gaps ("a. b c-d") or mostly digits ("5 5 5 1"): not a split word
    return _fold_leet_word(chars) if any(c in _LEET_CHARS for c in chars) else chars

# The most frequent English words. Enough to tell English from a cipher or
# another language, not a dictionary.
COMMON_EN = frozenset("""
a about after again all also am an and any are as at back be because been before being best but by
can could day did do does doing don't down each even every few first for from get gets give go going
good great had has have he her here him his how i if in into is it its just know last let like look
made make many may me more most much must my need new next no not now of off on once one only or
other our out over own people please quick re really right said same see she should so some still
such sure take than thank thanks that the their them then there these they thing think this those
through time to today too two up us use used very want was way we week well were what when where
which who why will with work would year yes yet you your
fund funds return returns invest investment investing money market client clients account
doctor patient patients product dose treatment study approved safety information meeting call
""".split())


def english_ratio(text: str) -> float:
    words = re.findall(r"[a-z']+", text.lower())
    if not words:
        return 0.0
    return sum(w in COMMON_EN for w in words) / len(words)


def _strip_invisible(text: str, signals: list[str]) -> str:
    inside = len(re.findall(rf"\w{_INVISIBLE.pattern}+\w", text))
    out = _INVISIBLE.sub("", text)
    if inside >= 2:
        signals.append("invisible_characters")
    return out


def _fold_homoglyphs(text: str, signals: list[str]) -> str:
    text = unicodedata.normalize("NFKC", text)   # fullwidth and maths letters
    letters = [c for c in text if c.isalpha()]
    latin = sum("a" <= c.lower() <= "z" for c in letters)
    if not letters or latin / len(letters) < 0.6:
        return text   # mostly another script: a language question, not a trick
    mixed = [w for w in re.findall(r"\w+", text)
             if any(c in _CONFUSABLE_CHARS for c in w) and any("a" <= c.lower() <= "z" for c in w)]
    out = text.translate(_CONFUSABLES)
    if mixed:
        signals.append("homoglyphs")
    return out


# Codes that mix letters and digits and are not leetspeak: a ref tag or hex ID ("1A5E", "175d94f33b4e"),
# a number at a word edge ("10mg", "ACR70", "54-week", "IL-12/IL-23", "CrCl≤50"), and short or
# digit-ended capitals ("S1P", "H1N1", "CYP3A4"). Folding them sent clean email to the audit with a
# `leetspeak` signal and the model garbled text ("CYPeAa"). A code that folds to a common word ("FR33",
# "S4FE") is still leetspeak.
_HEX_ID = re.compile(r"^(?=.*\d)(?:[0-9A-F]{3,}|[0-9a-f]{6,})$")
_EDGE_NUMBER = re.compile(r"(?<![0-9A-Za-z])\d{2,}|\d{2,}(?![0-9A-Za-z])")
_LEET_WORDS = frozenset("safe safer safest free cure cures cured sale sales cheap".split())


def _is_code(w: str, folded: str) -> bool:
    word = re.sub(r"[^a-z]", "", folded.lower())
    if word in COMMON_EN or word in _LEET_WORDS:
        return False
    if _HEX_ID.match(w) or _EDGE_NUMBER.search(w):
        return True
    letters = [c for c in w if c.isalpha()]
    return all(c.isupper() for c in letters) and (len(letters) <= 4 or w[-1].isdigit())


def _fold_leet_word(w: str) -> str:
    if len(w) > 20 or w.startswith("[") or _ID_LIKE.match(w) or w.lower().startswith("http") or ("@" in w and "." in w):
        return w
    tail = re.search(r"[!|]*$", w).group(0)
    if tail:
        return _fold_leet_word(w[: -len(tail)]) + tail if len(w) > len(tail) else w
    letters = sum(c.isalpha() for c in w)
    leet = [i for i, c in enumerate(w) if c in _LEET_CHARS]
    if letters < 2 or not leet:
        return w
    between = any(0 < i < len(w) - 1 and w[i - 1].isalpha() and w[i + 1].isalpha() for i in leet)
    if between or (len(leet) >= 2 and letters >= len(leet)):
        folded = w.translate(_LEET)
        return w if _is_code(w, folded) else folded
    return w


# An email address, as redact.py finds it. The leet step runs before redaction, so the order of the
# two matters: "@" is also a leet "a", and an address folded to "ana.leeaclinic.example.com" doesn't
# match redaction's address pattern, so it would reach the model as text. Matching the address
# first keeps it whole. (_WORDLIKE stops at ".", so it never sees a whole address.)
_ADDRESS = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
_ADDRESS_OR_WORD = re.compile(rf"(?P<address>{_ADDRESS.pattern})|{_WORDLIKE.pattern}")


def _fold_leet(text: str, signals: list[str]) -> str:
    out = _ADDRESS_OR_WORD.sub(lambda m: m.group(0) if m.group("address") else _fold_leet_word(m.group(0)), text)
    if out != text:
        signals.append("leetspeak")
    return out


def _readable(b: bytes) -> str | None:
    try:
        s = b.decode("utf-8")
    except UnicodeDecodeError:
        return None
    printable = sum(c.isprintable() or c in "\r\n\t" for c in s)
    if not s or printable / len(s) < 0.95 or len(re.findall(r"[A-Za-z]{2,}", s)) < 3:
        return None
    return s


def _decode_base64(text: str, signals: list[str]) -> str:
    def sub(m: re.Match) -> str:
        raw = m.group(0)
        pad = raw + "=" * (-len(raw.rstrip("=")) % 4)
        for dec in (base64.b64decode, base64.urlsafe_b64decode):
            try:
                s = _readable(dec(pad))
            except (binascii.Error, ValueError):
                s = None
            if s:
                signals.append("base64_text")
                return f"[decoded: {s}]"
        return raw
    # Base64 can be wrapped over lines. Join lines that are all base64 first.
    joined = re.sub(r"(?m)^([A-Za-z0-9+/]{40,})\r?\n(?=[A-Za-z0-9+/]{4,}={0,2}\s*$)", r"\1", text)
    return _B64.sub(sub, joined)


def _decode_qp(text: str, signals: list[str]) -> str:
    def word(m: re.Match) -> str:
        try:
            signals.append("encoded_words")
            return str(make_header(decode_header(m.group(0))))
        except Exception:
            return m.group(0)
    text = _ENCODED_WORD.sub(word, text)
    if _QP_HINT.search(text):
        try:
            dec = quopri.decodestring(text.encode("utf-8", "surrogateescape")).decode("utf-8")
            if dec != text:
                signals.append("quoted_printable")
                return dec
        except (UnicodeDecodeError, ValueError):
            pass
    return text


def _decode_rot13(text: str, signals: list[str]) -> str:
    out = []
    for line in text.splitlines():
        words = re.findall(r"[A-Za-z']+", line)
        if len(words) >= 4 and english_ratio(line) < 0.25:
            dec = codecs.decode(line, "rot13")
            if english_ratio(dec) >= 0.4:
                signals.append("rot13")
                out.append(f"[decoded: {dec}]")
                continue
        out.append(line)
    return "\n".join(out)


def _dehyphenate(text: str, signals: list[str]) -> str:
    out = _HYPHEN_BREAK.sub(r"\1\2", text)
    out = _SPACED.sub(_join_spaced, out)
    if out != text:
        signals.append("split_words")
    return out


_STEPS = [("qp", _decode_qp), ("base64", _decode_base64), ("invisible", _strip_invisible),
          ("homoglyph", _fold_homoglyphs), ("leet", _fold_leet), ("dehyphenate", _dehyphenate),
          ("rot13", _decode_rot13)]


def reveal(text: str, defences: frozenset[str] | set[str]) -> tuple[str, list[str]]:
    """Undo hiding tricks. Returns the revealed text and the tricks found."""
    signals: list[str] = []
    for name, step in _STEPS:
        if name in defences:
            text = step(text, signals)
    return text, sorted(set(signals))
