"""Approved-text check: is every approved block in the email unchanged?

An exact block is fine and is masked as [APPROVED:id] before the model reads
the email, so the model judges only the rep's own words. A sentence that is
close to a block but not equal to it is an edited block: the rep pasted
approved text and changed it. That goes back to the rep with the original.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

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


@dataclass
class EditedBlock:
    block_id: str
    sentence: str
    overlap: float
    block_name: str = ""  # the matched block's own name: an ID can be shared by two texts


@dataclass
class ApprovedResult:
    exact: list[str] = field(default_factory=list)
    edited: list[EditedBlock] = field(default_factory=list)
    missing_safety: bool = False
    masked_text: str = ""
    source: dict | None = None  # the live approved set's sha256 and age, when the check used one


def load_blocks(path: Path = DEFAULT_BLOCKS) -> list[Block]:
    data = json.loads(Path(path).read_text())
    return [Block(**b) for b in data["blocks"]]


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


def check(text: str, blocks: list[Block]) -> ApprovedResult:
    res = ApprovedResult()
    norm = normalise(text)
    spans = exact_spans(norm, blocks)
    found = {b.id for _, _, b in spans}
    res.exact = list(dict.fromkeys(b.id for b in blocks if b.id in found))   # pack order, each once
    masked, last = [], 0
    for i, j, b in spans:
        masked += [norm[last:i], f"[APPROVED:{b.id}]"]
        last = j
    masked = "".join(masked + [norm[last:]])

    block_sents = [(b, tokens(s)) for b in blocks for s in [b.text, *sentences(b.text)]]
    for sent in sentences(masked):
        if "[APPROVED:" in sent:
            continue
        st = tokens(sent)
        best = max(((jaccard(st, bt), b) for b, bt in block_sents), key=lambda x: x[0], default=(0.0, None))
        if best[1] is not None and best[0] >= NEAR_MISS:
            res.edited.append(EditedBlock(best[1].id, sent, round(best[0], 2), best[1].name))

    claim_ids = {b.id for b in blocks if b.kind == "claim"}
    safety_ids = {b.id for b in blocks if b.kind == "safety"}
    uses_claim = any(i in claim_ids for i in res.exact) or any(e.block_id in claim_ids for e in res.edited)
    res.missing_safety = uses_claim and not any(i in safety_ids for i in res.exact)
    res.masked_text = masked
    return res
