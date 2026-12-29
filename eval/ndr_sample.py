"""Render what a rep sees when the gateway returns an email.

    uv run python eval/ndr_sample.py              # decision model, if FOUNDRY_ENDPOINT is set
    MODEL=mock uv run python eval/ndr_sample.py   # offline

Runs two synthetic emails through the real check, takes the exact SMTP line
the gateway would answer with, and renders it the way a non-delivery report
shows it: Exchange's own generic text on top, the gateway's line in the
details. Writes docs/ndr/<name>.txt, .html and, when headless Chrome is
installed, .png.

The layout is simplified and carries no product branding. What it shows
exactly is the gateway's line. A real report from a test tenant
(28 Dec 2026) showed the gateway's text in the report's error line the same way.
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

OUT = ROOT / "docs" / "ndr"

SAMPLES = [
    ("pharma-returned", "pharma", "sam.rivera@fernhill.example", "dr.moss@clinic.example", "Product A",
     "Hi Dr. Moss,\n{PA-IND-01}\n{PA-ISI-01}\nIn my experience it's the safest option out there.\nSam"),
    ("finance-returned", "finance", "jordan.lee@quillfield.example", "a.rivera@example.org", "The note",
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
    box = ImageChops.difference(img, Image.new("RGB", img.size, "white")).getbbox()
    if box:
        img.crop((0, 0, img.width, min(img.height, box[3] + 24))).save(png)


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
        line = reject_line(v, str(uuid.uuid4()))
        text, page = render(name, sender, rcpt, subject, line, v.model or client.name)
        (OUT / f"{name}.txt").write_text(text)
        (OUT / f"{name}.html").write_text(page)
        if chrome:
            subprocess.run([chrome, "--headless", "--disable-gpu", "--no-sandbox", "--hide-scrollbars",
                            f"--screenshot={OUT / (name + '.png')}", "--window-size=880,600",
                            (OUT / f"{name}.html").as_uri()], check=True, capture_output=True, timeout=60)
            _trim(OUT / f"{name}.png")
        print(f"{name}: {line}")


if __name__ == "__main__":
    main()
