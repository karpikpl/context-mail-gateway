"""Render what a rep sees when the gateway returns an email, in both modes.

    uv run python eval/notice_sample.py              # decision model, if FOUNDRY_ENDPOINT is set
    MODEL=mock uv run python eval/notice_sample.py   # offline

Runs two synthetic emails through the real check and writes, to docs/notices/:

- <pack>-notice.html, .txt, .eml and .png: the branded notice (RETURN_MODE=notice),
  rendered by the gateway's own template code, the same MIME that Graph sends;
- <pack>-ndr.html, .txt and .png: the 550 line inside a simplified bounce
  (RETURN_MODE=ndr, and the fallback until the mailbox permission exists).

PNGs need headless Chrome. All names and addresses are invented.
"""
from __future__ import annotations

import html
import os
import shutil
import subprocess
import sys
import uuid
from email.message import EmailMessage
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from checker.check import Checker, load_pack  # noqa: E402
from checker.model import client_from_env  # noqa: E402
from checker.notice import reject_line  # noqa: E402
from gateway.notices import Notice, mime_message, render as render_notice  # noqa: E402
from gateway.server import notice_record  # noqa: E402

OUT = ROOT / "docs" / "notices"

SAMPLES = [
    ("pharma", "pharma", "sam.rivera@fernhill.example", "dr.moss@clinic.example", "Study summary",
     "Hi Dr. Moss,\nAs promised, the study summary from Thursday:\n{PA-EFF-02}\nSam"),
    ("finance", "finance", "jordan.lee@quillfield.example", "a.rivera@example.org", "The note",
     "Hi Ms. Rivera,\nHonestly I can't see a way this note loses you money. Worst case you just get your "
     "principal back in 2029.\nJordan"),
]


def body_with_blocks(pack: dict, body: str) -> str:
    from checker.check import pack_blocks
    for b in pack_blocks(pack):
        body = body.replace("{" + b.id + "}", b.text)
    return body


def render(name: str, sender: str, rcpt: str, subject: str, line: str, model: str) -> tuple[str, str]:
    domain = sender.split("@")[1]
    text = f"""From: postmaster@{domain}
To: {sender}
Subject: Undeliverable: {subject}

Your message to {rcpt} couldn't be delivered.
[Exchange's own explanation for a 5.7.1 rejection goes here. It is generic.]

{rcpt}
Remote server returned an error:

    {line}

Diagnostic information for administrators:
Generating server: <your-tenant-server>.outlook.com
{rcpt}
Remote server returned '{line}'

Original message headers: [attached]
Original message: [attached, so the rep can fix it and send it again]
"""
    flagged = line.split("Flagged: ", 1)[-1]
    parts = {}
    for key in ("Flagged", "Why", "Fix"):
        start = line.find(f"{key}: ")
        if start >= 0:
            end = min([line.find(f"{k}: ", start + 1) for k in ("Why", "Fix", "Ref") if line.find(f"{k}: ", start + 1) > 0]
                      + [line.find(" Ref ", start + 1) if line.find(" Ref ", start + 1) > 0 else len(line)])
            parts[key] = line[start + len(key) + 2:end].strip()
    del flagged
    rows = "".join(f"<tr><th>{k}</th><td>{html.escape(v)}</td></tr>" for k, v in parts.items())
    page = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><style>
body {{ font: 15px/1.45 "Segoe UI", system-ui, sans-serif; color: #1f2328; background: #fff; margin: 0; }}
.wrap {{ max-width: 820px; margin: 24px auto; padding: 0 24px; }}
.hdr {{ border-bottom: 1px solid #d0d7de; padding-bottom: 10px; margin-bottom: 18px; color: #57606a; font-size: 13px; }}
.hdr b {{ color: #1f2328; }}
h1 {{ font-size: 20px; font-weight: 600; margin: 0 0 6px; }}
.generic {{ color: #57606a; font-style: italic; margin-bottom: 18px; }}
.box {{ border: 1px solid #d0d7de; border-left: 4px solid #bf8700; border-radius: 6px; padding: 14px 16px; background: #fffbea; }}
.box table {{ border-collapse: collapse; }}
.box th {{ text-align: left; vertical-align: top; padding: 4px 14px 4px 0; width: 70px; }}
.box td {{ padding: 4px 0; }}
.diag {{ margin-top: 22px; font: 12px/1.5 ui-monospace, Consolas, monospace; color: #57606a;
         background: #f6f8fa; border-radius: 6px; padding: 12px; white-space: pre-wrap; word-break: break-word; }}
.note {{ margin-top: 14px; font-size: 12px; color: #6e7781; }}
</style></head><body><div class="wrap">
<div class="hdr"><b>Undeliverable: {html.escape(subject)}</b><br>From postmaster@{html.escape(domain)} to {html.escape(sender)}</div>
<h1>Your message to {html.escape(rcpt)} couldn't be delivered.</h1>
<div class="generic">[Exchange's own explanation for a 5.7.1 rejection appears here. It is generic.]</div>
<div class="box"><b>Returned by the compliance check, not sent</b><table>{rows}</table></div>
<div class="diag">Diagnostic information for administrators
Remote server returned '{html.escape(line)}'</div>
<div class="note">Illustration, layout simplified. The gateway's line is exact ({html.escape(model)}).</div>
<div class="note">The real report has the original message attached, so the rep can fix it and send it again.</div>
</div></body></html>"""
    return text, page


def _trim(png: Path) -> None:
    """Crop the empty space under the page, if Pillow is installed."""
    try:
        from PIL import Image, ImageChops
    except ImportError:
        return
    img = Image.open(png).convert("RGB")
    bg = img.getpixel((2, img.height - 2))
    box = ImageChops.difference(img, Image.new("RGB", img.size, bg)).getbbox()
    if box:
        img.crop((0, 0, img.width, min(img.height, box[3] + 24))).save(png)


def shoot(chrome: str | None, page: Path, width: int) -> None:
    if not chrome:
        return
    png = page.with_suffix(".png")
    subprocess.run([chrome, "--headless", "--disable-gpu", "--no-sandbox", "--hide-scrollbars",
                    f"--screenshot={png}", f"--window-size={width},1400", page.as_uri()],
                   check=True, capture_output=True, timeout=60)
    _trim(png)


def original(sender: str, rcpt: str, subject: str, body: str) -> bytes:
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = sender, rcpt, subject
    m["Date"] = "Tue, 29 Dec 2026 09:12:00 -0500"
    m.set_content(body)
    return m.as_bytes()


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    chrome = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")
    for name, pack_name, sender, rcpt, subject, body in SAMPLES:
        pack = load_pack(pack_name)
        client = client_from_env(os.environ.get("MODEL") or ("decision" if os.environ.get("FOUNDRY_ENDPOINT") else "mock"))
        v = Checker(client=client, pack=pack).check(subject, body_with_blocks(pack, body))
        if v.outcome != "return":
            print(f"{name}: check said {v.route}, not return; skipped")
            continue
        check_id = str(uuid.uuid4())
        line = reject_line(v, check_id)
        text, page = render(name, sender, rcpt, subject, line, v.model or client.name)
        (OUT / f"{name}-ndr.txt").write_text(text)
        (OUT / f"{name}-ndr.html").write_text(page)
        shoot(chrome, OUT / f"{name}-ndr.html", 880)
        raw = original(sender, rcpt, subject, body_with_blocks(pack, body))
        n = Notice(check_id, "returned", sender, [rcpt], raw, notice_record({"check_id": check_id}, v))
        mailbox = f"compliance@{sender.split('@')[1]}"
        _, html_notice, text_notice = render_notice(n, pack)
        (OUT / f"{name}-notice.html").write_text(html_notice)
        (OUT / f"{name}-notice.txt").write_text(text_notice)
        (OUT / f"{name}-notice.eml").write_bytes(mime_message(n, pack, mailbox))
        shoot(chrome, OUT / f"{name}-notice.html", 680)
        print(f"{name}: {line}")


if __name__ == "__main__":
    main()
