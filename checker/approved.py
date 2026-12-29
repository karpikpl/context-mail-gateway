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


@dataclass
class EditedBlock:
    block_id: str
    sentence: str
    overlap: float


@dataclass
class ApprovedResult:
    exact: list[str] = field(default_factory=list)
    edited: list[EditedBlock] = field(default_factory=list)
    missing_safety: bool = False
    masked_text: str = ""


def load_blocks(path: Path = DEFAULT_BLOCKS) -> list[Block]:
    data = json.loads(Path(path).read_text())
    return [Block(**b) for b in data["blocks"]]


def check(text: str, blocks: list[Block]) -> ApprovedResult:
    res = ApprovedResult()
    masked = normalise(text)
    for b in blocks:
        nb = normalise(b.text)
        if nb in masked:
            res.exact.append(b.id)
            masked = masked.replace(nb, f"[APPROVED:{b.id}]")

    block_sents = [(b, tokens(s)) for b in blocks for s in [b.text, *sentences(b.text)]]
    for sent in sentences(masked):
        if "[APPROVED:" in sent:
            continue
        st = tokens(sent)
        best = max(((jaccard(st, bt), b) for b, bt in block_sents), key=lambda x: x[0], default=(0.0, None))
        if best[1] is not None and best[0] >= NEAR_MISS:
            res.edited.append(EditedBlock(best[1].id, sent, round(best[0], 2)))

    claim_ids = {b.id for b in blocks if b.kind == "claim"}
    safety_ids = {b.id for b in blocks if b.kind == "safety"}
    uses_claim = any(i in claim_ids for i in res.exact) or any(e.block_id in claim_ids for e in res.edited)
    res.missing_safety = uses_claim and not any(i in safety_ids for i in res.exact)
    res.masked_text = masked
    return res
