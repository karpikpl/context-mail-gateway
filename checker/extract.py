"""From a MIME message to the text a recipient would read.

The check must read what the doctor or client sees, no more and no less:

- HTML is rendered to its visible text. Text styled to be invisible (display
  none, white on white, zero font size) is kept apart as hidden text, so it
  can't steer the model and its presence can be flagged.
- Inline tags join without a space, so "guar<b></b>anteed" reads as one word.
- Attachments and images are listed with their SHA-256. Plain-text ones are
  read. Anything else the check can't read is reported, so the caller can
  hold it unless the file is on the pack's approved list.

`visible_html=False` gives the older behaviour (every text node, joined with
spaces), kept so the adversarial eval can measure before and after.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from email.message import EmailMessage
from html.parser import HTMLParser

from . import quoted
from .normalise import jaccard, tokens

_BLOCK = {"p", "div", "br", "tr", "li", "ul", "ol", "table", "h1", "h2", "h3", "h4", "h5", "h6",
          "blockquote", "pre", "hr", "section", "article", "header", "footer", "td", "th"}
_SKIP = {"script", "style", "head", "title", "template", "noscript"}
_VOID = {"br", "hr", "img", "meta", "link", "input", "wbr", "col", "area", "base", "source"}
_WHITE = {"white", "#fff", "#ffffff", "rgb(255,255,255)", "rgba(255,255,255,1)"}


def _style(attrs: dict) -> dict[str, str]:
    out = {}
    for decl in (attrs.get("style") or "").split(";"):
        if ":" in decl:
            k, v = decl.split(":", 1)
            out[k.strip().lower()] = re.sub(r"\s+", "", v.strip().lower())
    return out


def _hides(attrs: dict, bg: str) -> bool:
    st = _style(attrs)
    if "hidden" in attrs:
        return True
    if st.get("display") == "none" or st.get("visibility") == "hidden":
        return True
    if st.get("opacity") in ("0", "0.0") or re.match(r"^0(px|pt|em|rem|%)?$", st.get("font-size", "x")):
        return True
    if st.get("max-height") in ("0", "0px") and st.get("overflow") == "hidden":
        return True
    colour = st.get("color")
    if colour and (colour == bg or (colour in _WHITE and bg in _WHITE)):
        return True
    return False


class _Visible(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.visible: list[str] = []
        self.hidden: list[str] = []
        self.stack: list[tuple[str, bool, str]] = []   # tag, hidden, background
        self.images = 0
        self.image_srcs: list[str] = []
        self.link_hrefs: list[str] = []   # visible links' href, for the prescribing-information link check
        self.mark_links = False           # html_text: mark where each link starts, to tell own from quoted

    # What a block boundary leaves in the visible text. The check needs only a
    # line break; _Readable marks lines and paragraphs for a reviewer.
    def _open(self, tag: str) -> str:
        return "\n"

    def _close(self, tag: str) -> str:
        return "\n"

    def _state(self) -> tuple[bool, str]:
        return (self.stack[-1][1], self.stack[-1][2]) if self.stack else (False, "white")

    def handle_starttag(self, tag, attrs_list):
        attrs = {k: (v or "") for k, v in attrs_list}
        hidden, bg = self._state()
        st = _style(attrs)
        bg = st.get("background-color") or st.get("background") or attrs.get("bgcolor", "").lower() or bg
        if tag == "img" and not attrs.get("src", "").lower().startswith("cid:"):
            self.images += 1   # a remote image: its pixels can carry text the check can't read
            self.image_srcs.append(attrs.get("src", "").strip())
        if tag in _BLOCK and not hidden:
            self.visible.append(self._open(tag))
        if tag in _VOID:
            return
        hides = hidden or tag in _SKIP or _hides(attrs, bg)
        if tag == "a" and not hides and attrs.get("href", "").strip():
            self.link_hrefs.append(attrs["href"].strip())
            if self.mark_links:
                self.visible.append(_LINK)
        self.stack.append((tag, hides, bg))

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break
        if tag in _BLOCK:
            self.visible.append(self._close(tag))

    def handle_data(self, data):
        hidden, _ = self._state()
        if self.stack and self.stack[-1][0] in _SKIP:
            return
        (self.hidden if hidden else self.visible).append(data)


class _AllText(HTMLParser):
    """The old reading: every text node, joined with spaces."""

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


_LINK = "\ue000"   # where a visible link starts, taken out of the text again


def html_text(html: str, visible_only: bool = True, image_srcs: list[str] | None = None,
              link_hrefs: list[str] | None = None, own_link_hrefs: list[str] | None = None,
              subject: str = "") -> tuple[str, str, int]:
    """(visible text, hidden text, image count). Remote image URLs are added
    to `image_srcs`, and visible links' href to `link_hrefs`, when given. `own_link_hrefs` gets
    the visible links in the sender's own text, not in a quoted earlier message (checker/quoted.py)."""
    if not visible_only:
        p = _AllText()
        p.feed(html)
        return " ".join(p.parts), "", html.lower().count("<img")
    p = _Visible()
    p.mark_links = True
    p.feed(html)
    if image_srcs is not None:
        image_srcs.extend(p.image_srcs)
    if link_hrefs is not None:
        link_hrefs.extend(p.link_hrefs)
    text = re.sub(r"[ \t\r\f\v]+", " ", "".join(p.visible))
    text = re.sub(r"\n\s*\n+", "\n", text).strip()
    if own_link_hrefs is not None and p.link_hrefs:
        # The i-th mark is the i-th link; a link counts as the sender's when its mark is in own text.
        i = 0
        for seg in quoted.split(text, subject):
            for _ in range(seg.text.count(_LINK)):
                if not seg.quoted and i < len(p.link_hrefs):
                    own_link_hrefs.append(p.link_hrefs[i])
                i += 1
    text = text.replace(_LINK, "")
    return text, " ".join("".join(p.hidden).split()), p.images


@dataclass
class Attachment:
    filename: str
    content_type: str
    sha256: str
    size: int
    text: str | None = None   # set when the check can read it


@dataclass
class Extracted:
    subject: str
    text: str
    hidden_text: str = ""
    attachments: list[Attachment] = field(default_factory=list)
    inline_images: int = 0
    image_urls: list[str] = field(default_factory=list)   # the remote images' src, when known
    link_urls: list[str] = field(default_factory=list)    # visible links' href in the HTML
    # The visible links in the sender's own text, not in a quoted earlier message. None: not worked out.
    own_link_urls: list[str] | None = None


def extract(msg: EmailMessage, visible_html: bool = True, read_attachments: bool = True) -> Extracted:
    subject = str(msg.get("Subject", ""))
    plains: list[str] = []
    htmls: list[str] = []
    hidden: list[str] = []
    atts: list[Attachment] = []
    images = 0
    urls: list[str] = []
    links: list[str] = []
    own_links: list[str] = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        ctype = part.get_content_type()
        disp = part.get_content_disposition()
        is_body_text = ctype in ("text/plain", "text/html") and disp != "attachment"
        if is_body_text:
            content = part.get_content()
            if ctype == "text/plain":
                plains.append(content)
            else:
                vis, hid, imgs = html_text(content, visible_html, urls, links, own_links, subject)
                htmls.append(vis)
                hidden.append(hid)
                images += imgs
            continue
        if not read_attachments:
            continue
        payload = part.get_payload(decode=True) or b""
        att = Attachment(part.get_filename() or f"unnamed.{ctype.split('/')[-1]}", ctype,
                         hashlib.sha256(payload).hexdigest(), len(payload))
        if ctype == "text/plain":
            att.text = payload.decode(part.get_content_charset() or "utf-8", "replace")
        atts.append(att)

    if not visible_html:
        # Old behaviour: every text part, in order.
        body = "\n".join(plains + htmls)
    else:
        # The recipient sees the HTML when there is one. A plain part that says
        # something else is read too, so a mismatch can't hide words.
        body_parts = list(htmls)
        for p in plains:
            if not htmls or max(jaccard(tokens(p), tokens(h)) for h in htmls) < 0.8:
                body_parts.append(p)
        body = "\n".join(body_parts)
    for a in atts:
        if a.text:
            body += f"\n[attachment {a.filename}]\n{a.text}"
    return Extracted(subject, body, " ".join(h for h in hidden if h), atts, images, urls, links, own_links)


# ------------------------------------------------------------------ for a reviewer

_SOFT, _HARD, _PARA = "\x00", "\x01", "\x02"
_PARA_END = {"p", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "table", "blockquote", "pre", "hr"}


class _Readable(_Visible):
    """Visible text with its lines and paragraphs, as a person reads the email:
    a block boundary is a line break, <br> a newline, the end of a paragraph,
    heading, list or table a blank line."""

    def _open(self, tag: str) -> str:
        return _HARD if tag == "br" else _SOFT

    def _close(self, tag: str) -> str:
        return _PARA if tag in _PARA_END else _SOFT


def _layout(raw: str) -> str:
    out, i = [], 0
    for m in re.finditer(f"[{_SOFT}{_HARD}{_PARA}\\s]*[{_SOFT}{_HARD}{_PARA}][{_SOFT}{_HARD}{_PARA}\\s]*", raw):
        out.append(raw[i:m.start()])
        run = m.group(0)
        hard = run.count(_HARD) + run.count("\n")
        n = 2 if _PARA in run else min(2, hard + (1 if _SOFT in run else 0)) or 1
        out.append("\n" * n)
        i = m.end()
    out.append(raw[i:])
    return "".join(out)


def _tidy(text: str) -> str:
    lines = [re.sub(r"[ \t\r\f\v\u00a0]+", " ", ln).strip() for ln in text.split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def readable_text(msg: EmailMessage) -> str:
    """The body as the recipient reads it, with line and paragraph breaks: the
    HTML part's visible text, or the plain part when there is no HTML. Hidden
    text and the subject are left out. For a reviewer only; the check reads
    extract()."""
    htmls, plains = [], []
    for part in msg.walk():
        if part.is_multipart() or part.get_content_disposition() == "attachment":
            continue
        ctype = part.get_content_type()
        if ctype == "text/html":
            p = _Readable()
            p.feed(part.get_content())
            # A newline in HTML source is a space to the reader; breaks come from the markup.
            raw = re.sub(r"[\r\n]+", " ", "".join(p.visible))
            htmls.append(_tidy(_layout(raw)))
        elif ctype == "text/plain":
            plains.append(_tidy(part.get_content()))
    return "\n\n".join(t for t in (htmls or plains) if t)
