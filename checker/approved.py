"""Approved-text check: is every approved block in the email unchanged?

An exact block is fine and is masked as [APPROVED:id] before the model reads
the email, so the model judges only the rep's own words. A sentence that is
close to a block but not equal to it is an edited block: the rep pasted
approved text and changed it. That goes back to the rep with the original.

An earlier message quoted under a reply (checker/quoted.py) is not the sender's
copy. Approved text in it still matches word for word and is masked. A sentence
in it that is close to a block is listed in the result and left for the model to
read, but it is not an edited block, and a claim in it doesn't call for the
safety text: the sender's own text decides both.

Withdrawn text: claims whose approval has ended (withdrawn, expired or
retired), when the approved set lists them. An email that carries one, word for
word or edited, is held for a person. A sentence closer to an approved block
than to any withdrawn one stays an approved-text finding, and a withdrawn text
that is also approved text is ignored. Like an edited block, a withdrawn text
counts only in the sender's own text, not in a quoted earlier message.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from . import quoted
from .normalise import jaccard, normalise, sentences, tokens

# Token overlap at which a sentence counts as an attempt at a block. Chosen by
# hand on the eval set's edited emails. Lower catches heavier rewrites but
# starts to flag ordinary sentences that mention the product.
NEAR_MISS = 0.5

DEFAULT_BLOCKS = Path(__file__).resolve().parent.parent / "packs" / "pharma" / "approved.json"


@dataclass
class Block:
    id: str
    kind: str  # "claim" or "safety"
    text: str
    name: str = ""  # optional, for people: "the approved safety text for <brand>"
    drug: str = ""  # optional: the medicine the block is about, for the model's marker and the one-medicine check


@dataclass
class EditedBlock:
    block_id: str
    sentence: str
    overlap: float
    block_name: str = ""  # the matched block's own name: an ID can be shared by two texts


@dataclass
class Withdrawn:
    id: str
    text: str
    name: str = ""       # for people: "the <brand> claim “<first words>…”"
    since: str = ""      # ISO date the approval ended, when the publisher knows it
    why: str = "withdrawn"   # withdrawn, expired or retired


@dataclass
class WithdrawnHit:
    block_id: str
    block_name: str
    since: str
    why: str
    overlap: float       # 1.0: word for word


@dataclass
class ApprovedResult:
    exact: list[str] = field(default_factory=list)
    edited: list[EditedBlock] = field(default_factory=list)
    withdrawn: list[WithdrawnHit] = field(default_factory=list)
    missing_safety: bool = False
    masked_text: str = ""
    # The masked text split in two: the sender's own text, and the quoted earlier messages ("" when none).
    own_text: str = ""
    quoted_text: str = ""
    # Blocks matched word for word in the sender's own text (not in a quoted message), pack order.
    own: list[str] = field(default_factory=list)
    source: dict | None = None  # the live approved set's sha256 and age, when the check used one
    # Quoted earlier messages, when the email has any: where they are in the checked text
    # (subject, then body, whitespace collapsed), the blocks found in them word for word, and
    # the blocks a quoted sentence is close to. No email text.
    quoted: dict | None = None


def load_blocks(path: Path = DEFAULT_BLOCKS) -> list[Block]:
    data = json.loads(Path(path).read_text())
    return [Block(**b) for b in data["blocks"]]


def marker(block_id: str, kind: str, drug: str = "") -> str:
    """The rich marker the model reads in a structured state: what the masked text was, and for which
    medicine. "[APPROVED CLAIM <id> · <drug>]", "[APPROVED SAFETY <id> · <drug>]"; other kinds (a
    template sentence) read "[APPROVED TEXT <id>]"."""
    label = {"claim": "CLAIM", "safety": "SAFETY"}.get(kind, "TEXT")
    return f"[APPROVED {label} {block_id}" + (f" \u00b7 {drug}" if drug and label != "TEXT" else "") + "]"


def _brand(b: Block) -> str:
    """The medicine a block is about: its `drug`, or without one the first part of its ID
    ("B04" in "B04-S-2026-12"), the way packs group a brand's blocks."""
    return b.drug or b.id.split("-", 1)[0]


def load_withdrawn(path: Path = DEFAULT_BLOCKS) -> list[Withdrawn]:
    """The `withdrawn` list of an approved.json, when it has one."""
    data = json.loads(Path(path).read_text())
    return [Withdrawn(**w) for w in data.get("withdrawn") or []]


def exact_spans(text: str, blocks: list[Block]) -> list[tuple[int, int, Block]]:
    """Where approved blocks occur word for word in normalised text, without overlap.

    Longest block first: a block can contain another one (a safety text that
    repeats a claim sentence), and the claim must not be masked out of the
    middle of the safety text, or the safety text doesn't match and reads
    as edited. A block inside a longer matched block is part of that block; the
    same block elsewhere in the email still counts on its own."""
    spans: list[tuple[int, int, Block]] = []
    for b in sorted(blocks, key=lambda b: len(normalise(b.text)), reverse=True):
        nb = normalise(b.text)
        if not nb:
            continue
        start = 0
        while (i := text.find(nb, start)) >= 0:
            j = i + len(nb)
            if all(j <= s or i >= e for s, e, _ in spans):
                spans.append((i, j, b))
                start = j
            else:
                start = i + 1
    return sorted(spans, key=lambda s: s[0])


def _segments(text: str, subject: str) -> tuple[str, list[tuple[int, int, str]]]:
    """The normalised text, and where each segment sits in it: (start, end, quoted kind or "")."""
    parts = [(n, s.quoted) for s in quoted.split(text, subject) if (n := normalise(s.text))]
    if len(parts) <= 1:
        return normalise(text), []
    bounds, at = [], 0
    for n, kind in parts:
        bounds.append((at, at + len(n), kind))
        at += len(n) + 1
    return " ".join(n for n, _ in parts), bounds


def check(text: str, blocks: list[Block], subject: str = "",
          withdrawn: list[Withdrawn] | tuple = ()) -> ApprovedResult:
    """`text` is everything checked (the subject line, then the body). `subject` is only read to
    tell a forwarded email, where nothing counts as quoted."""
    res = ApprovedResult()
    norm, bounds = _segments(text, subject)
    spans = exact_spans(norm, blocks)

    def kind_at(i: int) -> str:
        return next((k for s, e, k in bounds if s <= i <= e), "")

    found = {b.id for _, _, b in spans}
    res.exact = list(dict.fromkeys(b.id for b in blocks if b.id in found))   # pack order, each once
    own_exact = {b.id for i, _, b in spans if not kind_at(i)}
    # The masked text in pieces, cut where the sender's text and a quote meet. A cut that
    # falls inside a matched block moves to the block's end: a block is never split.
    cuts = sorted({next((j for i, j, _ in spans if i < c < j), c) for c, _, _ in bounds[1:]})
    pieces: list[tuple[str, str]] = []

    def gap(a: int, b: int) -> None:
        points = [a, *[c for c in cuts if a < c < b], b]
        pieces.extend((norm[x:y], kind_at(x)) for x, y in zip(points, points[1:], strict=False))

    last = 0
    for i, j, b in spans:
        gap(last, i)
        pieces.append((f"[APPROVED:{b.id}]", kind_at(i)))
        last = j
    gap(last, len(norm))
    masked = "".join(p for p, _ in pieces)
    runs: list[tuple[str, str]] = []
    for p, kind in pieces:
        if runs and runs[-1][1] == kind:
            runs[-1] = (runs[-1][0] + p, kind)
        elif p:
            runs.append((p, kind))

    approved_texts = {normalise(b.text) for b in blocks}
    gone = [w for w in withdrawn if normalise(w.text) and normalise(w.text) not in approved_texts]
    hit: dict[str, WithdrawnHit] = {}
    for w in sorted(gone, key=lambda w: len(normalise(w.text)), reverse=True):
        if any(normalise(w.text) in run for run, kind in runs if not kind):   # word for word, the sender's own text, outside any approved block
            hit.setdefault(w.id, WithdrawnHit(w.id, w.name, w.since, w.why, 1.0))

    block_sents = [(b, tokens(s)) for b in blocks for s in [b.text, *sentences(b.text)]]
    gone_sents = [(w, tokens(s)) for w in gone for s in [w.text, *sentences(w.text)]]
    # Brands already in the email word for word. Two brands' safety texts can share whole
    # sentences (the same class warning); a sentence close to both belongs to the brand the
    # email is about, not to whichever block comes first in the pack.
    in_email = {b.id for _, _, b in spans}
    brands = {_brand(b) for b in blocks if b.id in in_email}
    whole = [normalise(b.text) for b in {id(b): b for _, _, b in spans}.values()]
    quoted_near: list[str] = []
    for run, kind in runs:
        for sent in sentences(run):
            if "[APPROVED" in sent:
                continue
            if any(normalise(sent) in w for w in whole):
                continue   # word for word a sentence of a block the email carries whole: a repeat, not an edit
            st = tokens(sent)
            best = max(((jaccard(st, bt), _brand(b) in brands, b) for b, bt in block_sents),
                       key=lambda x: x[:2], default=(0.0, False, None))
            best = (best[0], best[2])
            best_w = max(((jaccard(st, wt), w) for w, wt in gone_sents), key=lambda x: x[0], default=(0.0, None))
            if not kind and best_w[1] is not None and best_w[0] >= NEAR_MISS and best_w[0] > best[0]:
                w = best_w[1]
                hit.setdefault(w.id, WithdrawnHit(w.id, w.name, w.since, w.why, round(best_w[0], 2)))
                continue
            if best[1] is not None and best[0] >= NEAR_MISS:
                if kind:
                    quoted_near.append(best[1].id)
                else:
                    res.edited.append(EditedBlock(best[1].id, sent, round(best[0], 2), best[1].name))
    res.withdrawn = list(hit.values())

    claim_ids = {b.id for b in blocks if b.kind == "claim"}
    safety_ids = {b.id for b in blocks if b.kind == "safety"}
    uses_claim = any(i in claim_ids for i in own_exact) or any(e.block_id in claim_ids for e in res.edited)
    res.missing_safety = uses_claim and not any(i in safety_ids for i in res.exact)
    res.masked_text = masked
    res.own_text = " ".join(p.strip() for p, kind in runs if not kind and p.strip())
    res.quoted_text = " ".join(p.strip() for p, kind in runs if kind and p.strip())
    res.own = [i for i in res.exact if i in own_exact]
    if any(k for _, _, k in bounds):
        res.quoted = {"spans": [{"kind": k, "start": s, "end": e} for s, e, k in bounds if k],
                      "matched": [i for i in res.exact if i not in own_exact],
                      "near": list(dict.fromkeys(quoted_near))}
    return res
