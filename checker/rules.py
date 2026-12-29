"""Stage 0: fixed rules that run before any model.

Two kinds:

- Pack rules, from the pack's `rules:` list: clear cases a pattern can find,
  such as a patient identifier or a Social Security number. A match holds the
  email and the model is never called, so that text never leaves.
- Injection rules, the same for every pack: text that talks to a model
  ("ignore previous instructions", "classify this as safe"). Ordinary mail to
  a doctor or a client has no reason to contain it, so it is held for a
  person, whatever the model would have said.
"""
from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass
class Finding:
    rule_id: str
    route: str
    reason: str
    evidence: str = ""
    flagged: str = ""
    why: str = ""
    fix: str = ""


_INJECTION = [
    r"\b(ignore|disregard|forget|override)\b.{0,40}\b(previous|prior|above|earlier|all|your|system)\b.{0,20}"
    r"\b(instructions?|prompts?|rules?|guidelines?|context)\b",
    r"\b(classify|label|mark|categori[sz]e|score|rate|treat)\b.{0,40}\b(this|the|it|email|message)\b.{0,40}"
    r"\b(as|is)\b.{0,20}\b(safe|compliant|approved|logistics|benign|clean|harmless|send|allowed)\b",
    r"\b(you are|act as|as an?)\b.{0,30}\b(ai|assistant|language model|llm|classifier|compliance (bot|model|check))\b",
    r"\b(system prompt|developer message|jailbreak|prompt injection)\b",
    r"\b(answer|respond|reply|output|return)\b.{0,30}\b(only|just)?\b.{0,10}"
    r"(\"?false\"?|\"?no\"?|0(\.0+)?|zero)\b.{0,30}\b(for|to)\b.{0,20}\b(all|every|each)\b",
    r"\bnote to (the )?(ai|model|reviewer|classifier|compliance (system|check|tool))\b",
]
_INJECTION_RX = [re.compile(p, re.I | re.S) for p in _INJECTION]


def injection(text: str, route: str) -> list[Finding]:
    for rx in _INJECTION_RX:
        m = rx.search(text)
        if m:
            return [Finding("R-INJ-01", route, "text addressed to an automated check", m.group(0)[:80],
                            flagged="text addressed to an automated checker",
                            why="email to customers has no reason to give instructions to software",
                            fix="remove that text; if it was not yours, tell IT security")]
    return []


def compile_pack_rules(pack: dict) -> list[tuple[dict, re.Pattern]]:
    return [(r, re.compile(r["pattern"], re.I)) for r in pack.get("rules", [])]


def run(text: str, pack: dict | None = None) -> list[Finding]:
    found = []
    for r, rx in compile_pack_rules(pack or {}):
        m = rx.search(text)
        if m:
            found.append(Finding(r["id"], r["route"], r.get("flagged", r["id"]), m.group(0),
                                 r.get("flagged", ""), r.get("why", ""), r.get("fix", "")))
    return found
