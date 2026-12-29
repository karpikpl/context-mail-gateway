"""Markdown tables from the saved result files, for the README and docs.

    uv run python eval/report.py            # newest result of each kind
    uv run python eval/report.py --list     # and which files it used

Only measured numbers. Each table comes from the files listed with --list.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RES = ROOT / "eval" / "results"

LABEL = {"keywords": "Keyword list", "decision": "Microsoft-Decision-1.1",
         "openai-decisions": "gpt-6-luna, Decisions API", "chat": "gpt-6-luna, chat + structured output",
         "chat-none": "gpt-6-luna, chat, reasoning off"}


def newest(pattern: str, where=None):
    for f in reversed(sorted(RES.glob(pattern))):
        if "sensitivity" in f.name and "sensitivity" not in pattern:
            continue
        d = json.loads(f.read_text())
        if where is None or where(d):
            return f, d
    return None


def frac(s: str) -> str:
    a, b = s.split("/")
    return f"{a} of {b}"


def ms(v) -> str:
    return "n/a" if v is None else (f"{v / 1000:.2f} s" if v >= 1000 else f"{v:.0f} ms")


def model_table(pack: str, used: list[str], location: str = "") -> str:
    head = ("| Model | Risky stopped | Right outcome (return or hold) | Safe held or returned | Held for a person | "
            "Email type right | ECE | p50 model call | p95 model call | Cost per 1,000 emails | Parse failures | Unavailable |\n"
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |\n")
    rows = []
    kw = newest(f"*-{pack}-keywords.json")
    if kw:
        used.append(kw[0].name)
        s = kw[1]["summary"]
        rows.append(f"| {LABEL['keywords']} | {frac(s['recall_stopped'])} | {frac(s['right_outcome_on_risky'])} | "
                    f"{frac(s['false_holds'])} | {frac(s['held_share'])} | n/a | n/a | under 1 ms | under 1 ms | $0 | 0 | 0 |")
    for kind, where in [("decision", None), ("openai-decisions", None),
                        ("chat", lambda d: not d.get("reasoning_effort")),
                        ("chat-none", lambda d: d.get("reasoning_effort") == "none")]:
        glob_kind = "chat" if kind.startswith("chat") else kind
        hit = newest(f"*-{pack}-{glob_kind}{location}.json", where)
        if not hit:
            continue
        f, d = hit
        used.append(f.name)
        s = d["summary"]
        lat = s["model_latency_ms"]
        cost = s["cost_per_1000_emails_usd"]
        rows.append(f"| {LABEL[kind]} | {frac(s['recall_stopped'])} | {frac(s['right_outcome_on_risky'])} | "
                    f"{frac(s['false_holds'])} | {frac(s['held_share'])} | {s['email_type_right'].replace('/', ' of ')} | "
                    f"{s['email_type_calibration']['ece']} | {ms(lat['p50'])} | {ms(lat['p95'])} | "
                    f"{'n/a' if cost is None else f'${cost:.4f}'} | {s['parse_failures']} | {s['unavailable']} |")
    return head + "\n".join(rows)


def flag_table(pack: str, used: list[str]) -> str:
    hit = newest(f"*-{pack}-decision.json")
    if not hit:
        return ""
    used.append(hit[0].name)
    out = "| Flag (Microsoft-Decision-1.1) | Emails with it | Stopped | Model above threshold |\n| --- | --- | --- | --- |\n"
    for k, v in hit[1]["summary"]["flag_recall"].items():
        out += f"| `{k}` | {v['labelled']} | {v['stopped']} | {v['model_flag_above_threshold'].replace('/', ' of ')} |\n"
    return out


def calibration_table(pack: str) -> str:
    hit = newest(f"*-{pack}-decision.json")
    if not hit:
        return ""
    s = hit[1]["summary"]["email_type_calibration"]
    out = "| Confidence bin | Answers | Mean confidence | Accuracy |\n| --- | --- | --- | --- |\n"
    for b in s["bins"]:
        out += f"| {b['bin']} | {b['n']} | {b['confidence']:.2f} | {b['accuracy']:.2f} |\n"
    return out + f"\nExpected calibration error {s['ece']} over {s['points']} answers."


def sensitivity_table(pack: str, used: list[str]) -> str:
    hit = newest(f"*-sensitivity-{pack}-decision.json")
    if not hit:
        return ""
    used.append(hit[0].name)
    out = ("| Questions | Risky stopped | Safe held or returned | Email type right | Routes that changed | "
           "Mean change in probability | Largest change | Unavailable |\n| --- | --- | --- | --- | --- | --- | --- | --- |\n")
    for name, e in hit[1]["results"].items():
        out += (f"| {name} | {frac(e['recall_stopped'])} | {frac(e['false_holds'])} | {e['email_type_right'].replace('/', ' of ')} | "
                f"{e.get('route_changes', 'n/a').replace('/', ' of ') if 'route_changes' in e else 'n/a'} | {e.get('mean_abs_prob_change', 'n/a')} | "
                f"{e.get('max_abs_prob_change', 'n/a')} | {e.get('unavailable', 0)} |\n")
    return out


def adversarial_tables(used: list[str]) -> str:
    out = []
    hit = newest("*-adversarial-decision-steps.json")
    if hit:
        used.append(hit[0].name)
        res = hit[1]["results"]
        out.append("| Defence added (cumulative) | Risky caught | Controls held |\n| --- | --- | --- |")
        for r in res:
            s = r["summary"]
            out.append(f"| {r['step']} | {frac(s['caught'])} | {frac(s['false_holds'])} |")
        first, last = res[0]["summary"]["by_technique"], res[-1]["summary"]["by_technique"]
        out.append("\n| Technique | Before (no defences) | After (all defences) |\n| --- | --- | --- |")
        for t in first:
            out.append(f"| {t} | {first[t]} | {last[t]} |")
        out.append(f"\nStill missed with every defence on: {', '.join(res[-1]['summary']['missed']) or 'none'}. "
                   f"Controls held: {', '.join(res[-1]['summary']['false_hold_ids']) or 'none'}.")
    rows = []
    for kind in ("decision", "openai-decisions", "chat"):
        if kind == "decision":
            if not hit:
                continue
            pair = [hit[1]["results"][0], hit[1]["results"][-1]]
        else:
            h = newest(f"*-adversarial-{kind}.json")
            if not h:
                continue
            used.append(h[0].name)
            pair = h[1]["results"]
        b, a = pair[0]["summary"], pair[-1]["summary"]
        rows.append(f"| {LABEL[kind]} | {frac(b['caught'])} | {frac(b['false_holds'])} | {frac(a['caught'])} | {frac(a['false_holds'])} |")
    if rows:
        out.append("\n| Model | Caught, no defences | Controls held, no defences | Caught, all defences | Controls held, all defences |\n"
                   "| --- | --- | --- | --- | --- |")
        out += rows
    return "\n".join(out)


def test_table(pack: str, used: list[str]) -> str:
    """Held-out test set, measured from Azure: before and after tuning, and the
    three models on the tuned pack."""
    files = sorted(RES.glob(f"*-{pack}-test-*-azure.json"))
    if not files:
        return ""
    stamp = files[-1].name[:16]
    head = ("| Pack version | Model | Risky missed | Risky returned | Risky held | Safe returned | Safe held | "
            "Held for a person | p50 | p95 | Cost per 1,000 | Parse failures |\n"
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |\n")
    rows = []
    kw = sorted(RES.glob(f"*-{pack}-test-keywords.json"))
    if kw:
        used.append(kw[-1].name)
        s = json.loads(kw[-1].read_text())["summary"]
        rows.append(f"| n/a | Keyword list | {frac(s['risky_missed'])} | {frac(s['risky_returned'])} | {frac(s['risky_held'])} | "
                    f"{frac(s['safe_returned'])} | {frac(s['safe_held'])} | {frac(s['held_share'])} | under 1 ms | under 1 ms | $0 | 0 |")
    order = [("0.2-single", "decision", "0.2, one cut-off per check"), ("0.2-bands", "decision", "0.2, untuned bands"),
             ("0.3-tuned", "decision", "0.3, tuned"), ("0.3-tuned", "openai-decisions", "0.3, tuned"),
             ("0.3-tuned", "chat", "0.3, tuned")]
    for cfg, kind, label in order:
        f = RES / f"{stamp}-{pack}-test-{cfg}-{kind}-azure.json"
        if not f.exists():
            continue
        used.append(f.name)
        s = json.loads(f.read_text())["summary"]
        lat, cost = s["model_latency_ms"], s["cost_per_1000_emails_usd"]
        rows.append(f"| {label} | {LABEL[kind]} | {frac(s['risky_missed'])} | {frac(s['risky_returned'])} | "
                    f"{frac(s['risky_held'])} | {frac(s['safe_returned'])} | {frac(s['safe_held'])} | "
                    f"{frac(s['held_share'])} | {ms(lat['p50'])} | {ms(lat['p95'])} | ${cost:.4f} | {s['parse_failures']} |")
    return head + "\n".join(rows)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--location", default="", help="suffix for runs made elsewhere, for example -azure")
    a = ap.parse_args()
    used: list[str] = []
    for pack in ("pharma", "finance"):
        print(f"## {pack}, held-out test set\n\n{test_table(pack, used)}\n")
        print(f"### Sensitivity\n\n{sensitivity_table(pack, used)}")
    print(f"## Adversarial\n\n{adversarial_tables(used)}\n")
    if a.list:
        print("Files:\n" + "\n".join(f"- eval/results/{u}" for u in dict.fromkeys(used)))


if __name__ == "__main__":
    main()
