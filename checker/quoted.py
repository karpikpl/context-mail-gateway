"""Earlier messages quoted in a reply: which lines of an email are someone's earlier message.

A reply carries the thread under it. The approved-text check needs to know, because a quoted
copy of approved text isn't the sender's edit: a mail client that puts "> " before every line,
or a recipient who trimmed the quote, makes approved text look changed.

Three forms are recognised, in plain text (the text of an HTML email after extraction):

- angle: lines that start with ">" (with or without a space, nested ">>"). The markers are
  taken off, so quoted approved text matches word for word again.
- wrote: the line "On <date>, <name> wrote:". When ">" lines follow, they are the quote and
  the line is its heading. When they don't, everything under the line is the quote.
- header: a block of "From:", "Sent:" (or "Date:"), "To:" and "Subject:" lines, as Outlook
  writes above the earlier message. Everything from that block down is the quote.

A forwarded message is not a quote: its text is new to this recipient, so the sender answers
for it like their own. A subject that starts with "FW:" or "Fwd:", or a "Forwarded message"
line above the header block, turns the recognition off.

Nothing is removed from the email: the model still reads quoted text, and the pack's rules
still run on it. The only difference is in checker/approved.py.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

_ANGLE = re.compile(r"^\s*(?:>\s?)+")
_WROTE = re.compile(r"^\s*On\b.{4,300}\bwrote:\s*$")
_FIELD = re.compile(r"^\s*\*{0,2}(From|Sent|Date|To|Subject)\*{0,2}\s*:", re.I)
_DIVIDER = re.compile(r"^\s*(?:-{2,}\s*Original Message\s*-{2,}|_{8,}|-{8,})\s*$", re.I)
_FORWARD_SUBJECT = re.compile(r"^\s*(?:fw|fwd)\s*:", re.I)
_FORWARD_LINE = re.compile(r"forwarded message", re.I)
_HEADER_LINES = 6   # the fields of one header block sit within this many lines


@dataclass
class Segment:
    text: str
    quoted: str = ""   # "" for the sender's own text, else "angle", "wrote" or "header"


def _header_at(lines: list[str], i: int) -> bool:
    m = _FIELD.match(lines[i])
    if not m or m.group(1).lower() != "from":
        return False
    seen = {f.group(1).lower() for line in lines[i:i + _HEADER_LINES] if (f := _FIELD.match(line))}
    return "subject" in seen and "to" in seen and bool(seen & {"sent", "date"})


def _wrote_at(lines: list[str], i: int) -> int:
    """How many lines the "On ... wrote:" heading takes at line i (it can wrap onto a second line); 0 if none."""
    if _WROTE.match(lines[i]):
        return 1
    if i + 1 < len(lines) and lines[i].lstrip().startswith("On ") and _WROTE.match(f"{lines[i].rstrip()} {lines[i + 1].strip()}"):
        return 2
    return 0


def split(text: str, subject: str = "") -> list[Segment]:
    """The email as segments in order, each the sender's own text or a quoted earlier message.
    An email with no quote, and a forwarded one, is one segment holding the text unchanged."""
    if _FORWARD_SUBJECT.match(subject):
        return [Segment(text)]
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    marked: list[tuple[str, str]] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if _header_at(lines, i):
            if any(_FORWARD_LINE.search(x) for x in [x for x in lines[:i] if x.strip()][-2:]):
                return [Segment(text)]
            if marked and _DIVIDER.match(marked[-1][0]):
                marked[-1] = (marked[-1][0], "header")
            marked += [(_ANGLE.sub("", x), "header") for x in lines[i:]]
            break
        if n := _wrote_at(lines, i):
            after = next((x for x in lines[i + n:] if x.strip()), "")
            if _ANGLE.match(after):
                marked += [(x, "wrote") for x in lines[i:i + n]]
                i += n
                continue
            marked += [(_ANGLE.sub("", x), "wrote") for x in lines[i:]]
            break
        if _ANGLE.match(line):
            marked.append((_ANGLE.sub("", line), "angle"))
        else:
            marked.append((line, ""))
        i += 1
    if not any(kind for _, kind in marked):
        return [Segment(text)]
    out: list[Segment] = []
    for line, kind in marked:
        # A blank line stays with the segment it follows.
        if out and (out[-1].quoted == kind or not line.strip()):
            out[-1].text += "\n" + line
        else:
            out.append(Segment(line, kind))
    return out
