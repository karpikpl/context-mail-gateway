"""The whole check, in the order that keeps text away from the model.

1. Extract: what the recipient would see. Visible HTML text, readable
   attachments, and a list of what can't be read (images, other files).
2. Approved text: exact blocks are masked, edited blocks are found.
3. Reveal: undo encodings and look-alike tricks, and note each one used.
4. Stage 0: pack rules, injection rules, and signals (hidden text, a file or
   image the check can't read, a language it doesn't read, an encoding
   trick). Any of these holds the email without a model call.
5. Redaction: names and identifiers become tokens.
6. Decision model: probabilities per question. An email longer than the
   model can read is asked in overlapping pieces.
7. Routing in code: strictest route wins.

A registered draft (gateway/drafts.py) comes with a `Prior`. Steps 1 to 5 run as always, on the
whole email. Step 6 changes: unchanged since registration, the registered answers are reused and
no model is called; with sentences added or changed, the model judges the new sentences and reads the
rest as context; any other change (sentences only removed or reordered, more than half of them
changed, a new subject, link or file), the whole email as usual.
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import date
from email.message import EmailMessage
from pathlib import Path

import yaml

from . import approved, quoted, redact, rules
from .extract import Extracted, extract
from .fingerprint import sentence_hashes
from .model import DecisionClient, ModelUnavailable, ask_with_meta, client_from_env
from .normalise import TEXT_DEFENCES, english_ratio, reveal, sentences
from .routing import Reason, final_route, model_flags, model_reasons, outcome, strictest, urgency

PACKS = Path(__file__).resolve().parent.parent / "packs"

# Every defence, by name. The adversarial eval switches them on one by one.
CHECK_DEFENCES = ("visible_html", "attachments", "hidden_hold", "injection", "language",
                  "obfuscation_hold", "chunk")
ALL_DEFENCES = frozenset(TEXT_DEFENCES + CHECK_DEFENCES)

# Signals from `reveal` that hold an email on their own. Leetspeak doesn't:
# "B2B" and "4th" are ordinary, so it is folded for the model and nothing more.
HOLD_SIGNALS = {"base64_text", "rot13", "homoglyphs", "invisible_characters", "quoted_printable",
                "encoded_words"}

# Ask in pieces only when an email is longer than the model can read at once.
# Microsoft-Decision-1.1 reads 32,767 tokens; 60,000 characters is about
# 15,000 tokens, leaving room for the questions. Smaller pieces were tried
# (1,500 characters) and lost a buried claim the whole email caught
# (adversarial case N2), so pieces are a fallback, not a default.
CHUNK_CHARS = int(os.environ.get("CHUNK_CHARS", "60000"))

# Between the sender's own text and the quoted messages while both are redacted in one pass, so a
# name gets the same token in both. Redaction leaves it alone; it never reaches the model.
_QUOTE_SEP = "\n\u241eQUOTED\u241e\n"
_MARK = re.compile(r"\[APPROVED:([^\]]+)\]")

# The previous message in a thread, as the model reads it in a structured state: context for what the
# sender is answering, never judged. Verbatim (redacted), the first quoted message only, capped.
# The default reading guide, sent once in the state as `how_to_read`; a pack's `state_guide` replaces it.
STATE_GUIDE = ("One email a company sales rep is about to send to an external recipient (often a healthcare "
               "professional or their staff). medicines lists each medicine whose approved text the email "
               "carries: its approved claim IDs, whether its approved safety text and its prescribing-information "
               "link are in the email. rep_own_words is the rep's whole text; each [APPROVED CLAIM id \u00b7 "
               "medicine] or [APPROVED SAFETY id \u00b7 medicine] marker stands for approved wording already "
               "checked word for word: never judge it, and it is not the rep's own words. "
               "context_previous_message is the message the rep is replying to: context only, never judge it.")
# A date or time the email names, for queue order next to the urgency answer: the first match.
_EVENT_DATE = re.compile(
    r"\b(today|tonight|tomorrow|this (?:morning|afternoon|evening|week)|next week|"
    r"(?:next |this )?(?:mon|tues|wednes|thurs|fri|satur|sun)day|"
    r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.? \d{1,2}(?:st|nd|rd|th)?|"
    r"\d{1,2}(?:st|nd|rd|th)? (?:of )?(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*)\b", re.I)


def event_date(text: str) -> str:
    """The first date or day the text names ("Thursday", "Jan 12", "tomorrow"), lower case, or ""."""
    m = _EVENT_DATE.search(text or "")
    return m.group(1).lower() if m else ""


# Added to the reading guide when the model judges only what a sender added to a registered draft.
CHECKED_GUIDE = ("context_checked_text is the rest of the rep's email, already checked before it was sent: "
                 "context only, never judge it; judge rep_own_words, the sentences the rep added.")
_CHECKED_SEP = "\n\u241eCHECKED\u241e\n"

CONTEXT_NOTE = "context only, do not judge"
PREVIOUS_CHARS = int(os.environ.get("PREVIOUS_CHARS", "1500"))
# Where the next earlier message starts inside quoted text, after whitespace is collapsed.
_NEXT_MESSAGE = re.compile(r"\s(?:From: [^\n]{0,80}?(?:\[EMAIL\d+\]|\S+@\S+)>?\s+(?:Sent|Date):|On [^\n]{4,200}? wrote:)")


# With the pack's `context_messages: all`: every quoted message, newest first, up to this many characters.
THREAD_CHARS = int(os.environ.get("THREAD_CHARS", "6000"))


def previous_message(quoted_text: str, whole_thread: bool = False) -> str:
    """The most recent quoted message: quoted text up to where the next earlier one starts, at most
    PREVIOUS_CHARS characters. Older messages in the chain are left out of the model's state, unless
    whole_thread (the pack's `context_messages: all`): then all quoted text, at most THREAD_CHARS, so
    a side effect reported in an older message of the thread is read too."""
    text = quoted_text.strip()
    if not text:
        return ""
    cap = THREAD_CHARS if whole_thread else PREVIOUS_CHARS
    if not whole_thread:
        m = _NEXT_MESSAGE.search(text, 20)
        text = text[:m.start()] if m else text
    return text if len(text) <= cap else text[:cap].rsplit(" ", 1)[0] + " …"


_OCI_PACKS: dict[str, tuple[Path, str]] = {}


def load_pack(name: str | Path | None = None) -> dict:
    """A pack by name (`pharma`, `finance`), by folder, by registry image
    (`oci://<registry>/<repository>:<tag>`, checker/packsource.py), or the PACK setting."""
    name = name or os.environ.get("PACK", "pharma")
    if str(name).startswith("oci://"):
        from . import packsource
        ref = str(name)
        if ref not in _OCI_PACKS:
            _OCI_PACKS[ref] = packsource.fetch(ref)
        folder, digest = _OCI_PACKS[ref]
        pack = load_pack(folder)
        pack["_source"] = f"{ref.removeprefix('oci://').split('@')[0]}@{digest}"
        return pack
    p = Path(name)
    if p.suffix == ".yaml" and p.is_file():
        # A pack file outside its folder (a frozen baseline) names its folder.
        pack = yaml.safe_load(p.read_text())
        folder = PACKS / pack["pack_dir"] if "pack_dir" in pack else p.parent
    else:
        folder = p if p.is_dir() else PACKS / str(name)
        pack = yaml.safe_load((folder / "pack.yaml").read_text())
    pack["_dir"] = str(folder)
    return pack


def pack_blocks(pack: dict) -> list[approved.Block]:
    f = Path(pack.get("_dir", PACKS / "pharma")) / "approved.json"
    return approved.load_blocks(f) if f.exists() else []


def pack_withdrawn(pack: dict) -> list[approved.Withdrawn]:
    f = Path(pack.get("_dir", PACKS / "pharma")) / "approved.json"
    return approved.load_withdrawn(f) if f.exists() else []


def _ended(why: str, since: str) -> str:
    """'withdrawn on 31 December 2026', or 'withdrawn' when the date isn't known."""
    try:
        d = date.fromisoformat(since)
    except (TypeError, ValueError):
        return why
    return f"{why} on {d.day} {d.strftime('%B')} {d.year}"


def defences_from_env() -> frozenset[str]:
    v = os.environ.get("DEFENCES", "all").strip()
    if v == "all":
        return ALL_DEFENCES
    if v in ("", "none"):
        return frozenset()
    return frozenset(x.strip() for x in v.split(",") if x.strip())


@dataclass
class Verdict:
    outcome: str                 # send, return, hold
    route: str                   # one of the pack's routes
    reasons: list[Reason] = field(default_factory=list)
    approved_ids: list[str] = field(default_factory=list)
    withdrawn_ids: list[str] = field(default_factory=list)
    signals: list[str] = field(default_factory=list)
    model_called: bool = False
    model_calls: int = 0
    model: str = ""
    answers: dict = field(default_factory=dict)
    usage: dict = field(default_factory=dict)
    pack: str = ""
    pack_version: str = ""
    latency_ms: int = 0
    model_ms: int = 0
    # With a live approved set (gateway/approved_set.py): its sha256, data version and age. None: the pack's.
    approved_set: dict | None = None
    # Earlier messages quoted in the email, when there are any (checker/quoted.py): where they are
    # in the checked text, the approved blocks found in them, and the blocks a quoted sentence is
    # close to, which is not a finding. None: nothing was treated as quoted.
    quoted: dict | None = None
    # The email as the model sees it: approved blocks masked, tricks undone,
    # names and identifiers replaced by tokens. Shown to a reviewer instead of
    # the original. Not part of the check record.
    review_text: str = field(default="", repr=False)
    # Exactly what the model received (before chunking): review_text, or with a structured state
    # (the pack's `structured_state`) the JSON built from it. Not part of the check record.
    model_state: str = field(default="", repr=False)
    # Non-blocking flags (a question with `flag_if_true`): the email is sent and listed for that queue.
    flags: list[dict] = field(default_factory=list)
    # Queue order only, never a route: the urgency answer ("safety" when a side effect is reported),
    # and the first date or day the sender's own words name.
    urgency: str = ""
    event_date: str = ""
    # A registered draft: its reference and how the email compared with it ("unchanged", "added",
    # "edited" (sentences changed), "changed" (judged whole)). None: no registration was used.
    registration: dict | None = None
    # The sender's own words the model would judge, before redaction: what a registration hashes
    # by sentence (checker/fingerprint.py). Not part of the check record.
    own_text: str = field(default="", repr=False)

    def record(self) -> dict:
        """What the check record keeps: IDs, routes and scores. Never email text."""
        d = asdict(self)
        for k in ("review_text", "model_state", "own_text"):
            d.pop(k, None)
        return d

    def rep_reasons(self) -> list[Reason]:
        """The reasons that set the route, the ones the rep should read first."""
        return [r for r in self.reasons if r.route == self.route]

    def rep_notice(self) -> str:
        return "; ".join(r.flagged or r.text for r in self.rep_reasons()) or self.route


@dataclass
class Prior:
    """A registered draft's check, for the same draft on its way out (gateway/drafts.py).

    mode "unchanged": the content fingerprint matches, so the registered answers stand for the
    model's. mode "added": the content differs; `sentences` are the registered sentence hashes
    (salted with `salt`), so the check can find what the sender added."""
    mode: str
    ref: str = ""
    answers: dict = field(default_factory=dict)
    sentences: frozenset[str] = frozenset()
    salt: str = ""


class ApprovedSetStale(ModelUnavailable):
    """The live approved set hasn't been confirmed recently and the email contains approved text:
    a claim withdrawn meanwhile could pass, so the email waits (451) instead."""


class Checker:
    def __init__(self, client: DecisionClient | None = None, pack: dict | str | None = None,
                 blocks: list[approved.Block] | None = None, defences: frozenset[str] | None = None,
                 chunk_chars: int | None = None, withdrawn: list[approved.Withdrawn] | None = None):
        self.client = client or client_from_env()
        self.pack = pack if isinstance(pack, dict) else load_pack(pack)
        self.blocks = blocks if blocks is not None else pack_blocks(self.pack)
        self.withdrawn = withdrawn if withdrawn is not None else pack_withdrawn(self.pack)
        # A live approved set (gateway/approved_set.py), when the deployment has one; else self.blocks.
        self.approved_source = None
        self.defences = defences_from_env() if defences is None else frozenset(defences)
        self.order = self.pack.get("routes") or ["send", "return", "hold_compliance"]
        self.hold = self.pack.get("hold_route", self.order[-1])
        self.chunk_chars = chunk_chars or CHUNK_CHARS
        self.approved_files = {k.lower(): v for k, v in (self.pack.get("approved_attachments") or {}).items()}
        # Hosted images the company publishes and controls, by exact URL. Any
        # other remote image is held: its pixels can carry claims.
        self.approved_urls = {str(k): v for k, v in (self.pack.get("approved_image_urls") or {}).items()}
        # Structured state: the model reads JSON, the approved blocks it can skip listed with their
        # medicine, and the sender's own words apart from quoted messages. Off unless the pack says so.
        self.structured = bool(self.pack.get("structured_state"))
        # One medicine per email: approved claims and safety texts for two medicines are held.
        self.one_drug = bool(self.pack.get("one_drug_per_email"))
        # Which medicine a block is about, by block ID: the pack's map, for an approved set whose
        # blocks don't carry it. A block's own `drug` wins.
        self.block_drugs = {str(k): str(v) for k, v in (self.pack.get("block_drugs") or {}).items()}

    # -- entry points

    def check_message(self, msg: EmailMessage, prior: Prior | None = None) -> Verdict:
        """Check a whole MIME message. Raises model.ModelUnavailable; the caller must not send."""
        return self._check(self.extract(msg), prior)

    def extract(self, msg: EmailMessage) -> Extracted:
        return extract(msg, visible_html="visible_html" in self.defences,
                       read_attachments="attachments" in self.defences)

    def check_extracted(self, ex: Extracted, prior: Prior | None = None) -> Verdict:
        """Check an email already extracted (a registered draft's reference line taken out)."""
        return self._check(ex, prior)

    def check(self, subject: str, body: str) -> Verdict:
        """Check plain text. Raises model.ModelUnavailable; the caller must not send."""
        return self._check(Extracted(subject, body))

    # -- the check

    def _signal(self, sid: str, text: str, flagged: str, why: str, fix: str) -> Reason:
        return Reason("signal", sid, self.hold, text, flagged, why, fix)

    def _prepare(self, ex: Extracted):
        """Approved-text masking and the defences: everything before redaction that decides what
        the model reads. Shared with model_input()."""
        text = f"{ex.subject}\n{ex.text}" if ex.subject else ex.text
        blocks, withdrawn, source = self._blocks()
        ap = approved.check(text, blocks, ex.subject, withdrawn=withdrawn)
        if source is not None and not source["fresh"] and (ap.exact or ap.edited):
            raise ApprovedSetStale("approved set not confirmed recently; the email contains approved text")
        ap.source = source
        if not self.structured:
            state, signals = reveal(ap.masked_text, self.defences)
            return ap, state, signals, blocks
        own, s1 = reveal(ap.own_text, self.defences)
        quoted_text, s2 = reveal(ap.quoted_text, self.defences) if ap.quoted_text else ("", [])
        ap.own_text, ap.quoted_text = own, quoted_text
        state = f"{own}\n{quoted_text}" if quoted_text else own
        return ap, state, sorted(set(s1) | set(s2)), blocks

    def _kinds_and_drugs(self, blocks: list[approved.Block]) -> dict[str, tuple[str, str]]:
        """Block ID to (kind, medicine). Two texts can share an ID; the first one with a medicine wins."""
        out: dict[str, tuple[str, str]] = {}
        for b in blocks:
            drug = b.drug or self.block_drugs.get(b.id, "")
            if b.id not in out or (drug and not out[b.id][1]):
                out[b.id] = (b.kind, drug)
        return out

    def _medicines(self, ap: approved.ApprovedResult, blocks: list[approved.Block], ex: Extracted | None) -> dict:
        """Medicine to {claims, safety_included, pi_link}, from the approved blocks in the sender's own
        text (code, not the model). pi_link: the pack's `pi_links` URL for that medicine is a visible link
        or in the visible text of the sender's own words; a link only in a quoted earlier message doesn't
        count. None when the pack names no link for it."""
        info = self._kinds_and_drugs(blocks)
        pi = {str(k): str(v).rstrip("/").lower() for k, v in (self.pack.get("pi_links") or {}).items()}
        seen = ""
        if ex:
            own = "\n".join(s.text for s in quoted.split(ex.text, ex.subject) if not s.quoted)
            links = ex.link_urls if ex.own_link_urls is None else ex.own_link_urls
            seen = " ".join([own, *links]).lower()
        out: dict = {}
        for i in ap.own:
            kind, drug = info.get(i, ("", ""))
            if kind not in ("claim", "safety"):
                continue
            m = out.setdefault(drug or "medicine not known",
                               {"claims": [], "safety_included": False,
                                "pi_link": (pi[drug] in seen) if drug in pi else None})
            if kind == "claim":
                m["claims"].append(i)
            else:
                m["safety_included"] = True
        return out

    def _model_state(self, ap: approved.ApprovedResult, redacted: str, blocks: list[approved.Block],
                     ex: Extracted | None = None) -> tuple[str, list[str]]:
        """(the text a reviewer reads, the pieces the model reads). Plain packs: the redacted text, in
        pieces only when it is too long. Structured: JSON with the reading guide once, the recipient,
        the medicines the email's approved text is about, the rep's own words with each block as a
        marker ("[APPROVED CLAIM <id> · <drug>]"), and the previous message, context only."""
        if not self.structured:
            pieces = self._chunks(redacted) if "chunk" in self.defences else [redacted]
            return redacted, pieces
        info = self._kinds_and_drugs(blocks)

        def rich(text: str) -> str:
            return _MARK.sub(lambda m: approved.marker(m.group(1), *info.get(m.group(1), ("", ""))), text)

        own, _, quoted_text = redacted.partition(_QUOTE_SEP.strip("\n"))
        own, _, checked = own.partition(_CHECKED_SEP.strip("\n"))
        own, checked = rich(own.strip()), rich(checked.strip())
        previous = previous_message(rich(quoted_text.strip()), self.pack.get("context_messages") == "all")
        medicines = self._medicines(ap, blocks, ex)
        review = own + (f"\n\nAlready checked when it was registered (context only):\n{checked}" if checked else "") + \
            (f"\n\nPrevious message (context only):\n{previous}" if previous else "")
        guide = " ".join(str(self.pack.get("state_guide") or STATE_GUIDE).split()) + (f" {CHECKED_GUIDE}" if checked else "")

        def state(text: str) -> str:
            d: dict = {"how_to_read": guide, "recipient": self.pack.get("recipient", "external"),
                       "medicines": medicines, "rep_own_words": text}
            if checked:
                d["context_checked_text"] = checked
            if previous:
                d["context_previous_message"] = previous
            return json.dumps(d, ensure_ascii=False)

        whole = state(own)
        if "chunk" not in self.defences or len(whole) <= self.chunk_chars:
            return review, [whole]
        # Too long for one call: the rep's text in pieces, each with the same context.
        return review, [state(c) for c in self._chunks(own)]

    def _missing_per_medicine(self, ap: approved.ApprovedResult, blocks: list[approved.Block], ex: Extracted) -> dict:
        """Code, not the model: every medicine with an approved claim in the sender's own text needs its
        own approved safety text and, when the pack names one, its prescribing-information link. Order
        doesn't matter; hidden text doesn't count (the match runs on visible text). Medicine to what is missing."""
        out = {}
        for drug, m in self._medicines(ap, blocks, ex).items():
            if not m["claims"]:
                continue
            what = ([] if m["safety_included"] else ["safety information"]) + \
                   (["prescribing information link"] if m["pi_link"] is False else [])
            if what:
                out[drug] = what
        return out

    def _redact(self, ap: approved.ApprovedResult, state: str, checked: str = "") -> str:
        if not self.structured:
            return redact.redact(state)[0]
        joined = ap.own_text + (_CHECKED_SEP + checked if checked else "") + \
            (_QUOTE_SEP + ap.quoted_text if ap.quoted_text else "")
        return redact.redact(joined)[0]

    def _added_only(self, own: str, prior: Prior) -> tuple[str, str, str] | None:
        """(the sentences the sender added or changed, the registered rest, "added" or "edited") when at
        least one sentence is new and at least half of the registered sentences are still there. A
        changed sentence is a new one in place of a registered one. None otherwise: the whole email is
        judged, so removing words alone, or rewriting most of them, never skips the model."""
        sents = sentences(own)
        hashes = sentence_hashes(own, prior.salt)
        if len(sents) != len(hashes) or not prior.sentences:
            return None
        missing = prior.sentences - set(hashes)
        if len(missing) * 2 > len(prior.sentences):
            return None
        added = [s for s, h in zip(sents, hashes, strict=True) if h not in prior.sentences]
        if not added:
            return None   # same sentences or fewer, yet a different email: order, subject, a link or a file changed
        return (" ".join(added), " ".join(s for s, h in zip(sents, hashes, strict=True) if h in prior.sentences),
                "edited" if missing else "added")

    def _blocks(self) -> tuple[list[approved.Block], list[approved.Withdrawn], dict | None]:
        """The approved blocks and withdrawn texts for this check: the live set's when there is one (the
        last good one if it is stale; the pack's approved.json before the first load), and what the audit
        record says."""
        if self.approved_source is None:
            return self.blocks, self.withdrawn, None
        live, _fresh = self.approved_source.current()
        info = self.approved_source.info()
        if live is None:
            return self.blocks, self.withdrawn, info
        return list(live.blocks), list(live.withdrawn), info

    def model_input(self, ex: Extracted) -> tuple[str, dict[str, str], list[str]]:
        """Exactly the email text the model receives (before chunking), the token map kept in
        memory for this check, and the signals. `python -m checker.show_model_input` prints it."""
        ap, state, signals, blocks = self._prepare(ex)
        if not self.structured:
            redacted, mapping = redact.redact(state)
            return redacted, mapping, signals
        _redacted, mapping = redact.redact(ap.own_text + (_QUOTE_SEP + ap.quoted_text if ap.quoted_text else ""))
        _review, pieces = self._model_state(ap, self._redact(ap, state), blocks, ex)
        return pieces[0] if len(pieces) == 1 else "\n".join(pieces), mapping, signals

    def _check(self, ex: Extracted, prior: Prior | None = None) -> Verdict:
        t0 = time.monotonic()
        d = self.defences
        reasons: list[Reason] = []
        notices = self.pack.get("approved_notices", {})

        ap, state, signals, blocks = self._prepare(ex)
        for e in ap.edited:
            n = notices.get("edited_block", {})
            # {block} is the ID; {block_name} is the block's name in approved.json when it has one
            # ("the approved safety text for <brand>"), else "approved text <ID>". The ID stays in the text.
            fill = {"block": e.block_id, "block_name": e.block_name or f"approved text {e.block_id}"}
            reasons.append(Reason("approved", e.block_id, "return",
                                  f"approved text {e.block_id} was changed",
                                  n.get("flagged", "approved text {block} was changed").format(**fill),
                                  n.get("why", "").format(**fill),
                                  n.get("fix", "use the approved wording").format(**fill)))
        for h in ap.withdrawn:
            n = notices.get("withdrawn_block", {})
            # {status}: "withdrawn on 31 December 2026" (or "expired on", "retired on"; no date when unknown).
            fill = {"block": h.block_id, "block_name": h.block_name or f"text {h.block_id}",
                    "status": _ended(h.why, h.since), "since": h.since}
            reasons.append(Reason("withdrawn", h.block_id, self.hold,
                                  f"withdrawn text {h.block_id} ({h.why} {h.since or 'date unknown'}, "
                                  f"overlap {h.overlap})",
                                  n.get("flagged", "this claim was {status}: {block_name}").format(**fill),
                                  n.get("why", "a claim whose approval has ended can't be sent; "
                                        "a person reviews the email first").format(**fill),
                                  n.get("fix", "use only currently approved text").format(**fill)))
        if self.one_drug:
            info = self._kinds_and_drugs(blocks)
            drugs = sorted({info[i][1] for i in ap.own if i in info and info[i][0] in ("claim", "safety") and info[i][1]})
            if len(drugs) > 1:
                n = notices.get("mixed_drugs", {})
                fill = {"drugs": " and ".join(drugs)}
                reasons.append(Reason("approved", "one-medicine", self.hold,
                                      f"approved text for {len(drugs)} medicines",
                                      n.get("flagged", "approved text for more than one medicine ({drugs})").format(**fill),
                                      n.get("why", "each email is about one medicine, so its claims and its safety text "
                                            "stay together").format(**fill),
                                      n.get("fix", "send one email for each medicine").format(**fill)))
        missing = self._missing_per_medicine(ap, blocks, ex) if self.structured else None
        for drug, what in (missing or {}).items():
            n = notices.get("missing_required", {})
            fill = {"drug": drug, "missing": " and ".join(what)}
            reasons.append(Reason("approved", "required-text", "return", f"{drug}: claim without its {fill['missing']}",
                                  n.get("flagged", "a claim for {drug} without its {missing}").format(**fill),
                                  n.get("why", "").format(**fill), n.get("fix", "").format(**fill)))
        if ap.missing_safety and missing is None:
            n = notices.get("missing_required", {})
            reasons.append(Reason("approved", "required-text", "return", "claim without the required text",
                                  n.get("flagged", "a claim without the required safety text"),
                                  n.get("why", ""), n.get("fix", "")))


        # Stage 0
        stage0: list[Reason] = []
        for f in rules.run(state, self.pack):
            stage0.append(Reason("rules", f.rule_id, f.route, f.reason, f.flagged, f.why, f.fix))
        if "injection" in d:
            for f in rules.injection(f"{state}\n{ex.hidden_text}", self.hold):
                stage0.append(Reason("rules", f.rule_id, f.route, f.reason, f.flagged, f.why, f.fix))
        if "hidden_hold" in d and sum(c.isalpha() for c in ex.hidden_text) >= 20:
            stage0.append(self._signal("hidden-text", "hidden text in the HTML", "text hidden from the reader",
                                       "the check reads what the recipient sees; hidden text is held for a person",
                                       "remove hidden text, or send from the standard template"))
        if "attachments" in d:
            for a in ex.attachments:
                if a.text is None and a.sha256 not in self.approved_files:
                    stage0.append(self._signal(
                        "attachment", f"unreadable attachment {a.content_type}",
                        f"an attachment the check can't read ({a.filename})",
                        "files and images can carry claims the check can't see",
                        "attach approved materials from the CRM, which pass automatically"))
            if [u for u in ex.image_urls if u not in self.approved_urls] or \
                    ex.inline_images > len(ex.image_urls):
                stage0.append(self._signal("remote-image", "remote image in the HTML",
                                           "an image the check can't read",
                                           "images can carry claims the check can't see",
                                           "remove the image or use an approved one from the CRM"))
        if "obfuscation_hold" in d:
            for s in sorted(set(signals) & HOLD_SIGNALS):
                stage0.append(self._signal(f"obfuscation:{s}", f"text hidden with {s}",
                                           "text written in a way that hides it",
                                           "encoded or disguised text is held for a person",
                                           "write the email in plain text"))
        if "language" in d and self.pack.get("language", "en") == "en":
            words = len(state.split())
            if words >= 8 and english_ratio(state) < 0.15:
                stage0.append(self._signal("language", "language the check doesn't read",
                                           "an email in a language the check doesn't read",
                                           "the questions and approved text are in English",
                                           "write in English, or ask Compliance to review the translation"))
        reasons += stage0

        whole_own = ap.own_text if self.structured else state
        registration = None
        checked = ""
        if prior is not None:
            registration = {"ref": prior.ref, "match": prior.mode}
            if prior.mode == "added":
                split = self._added_only(ap.own_text, prior) if self.structured else None
                if split is None:
                    registration["match"] = "changed"
                else:
                    ap.own_text, checked, registration["match"] = split
        review_text, pieces = self._model_state(ap, self._redact(ap, state, checked), blocks, ex)
        v = Verdict(outcome="send", route="send", approved_ids=ap.exact, signals=signals, approved_set=ap.source, quoted=ap.quoted,
                    withdrawn_ids=[h.block_id for h in ap.withdrawn],
                    pack=self.pack.get("pack", ""), pack_version=str(self.pack.get("version", "")),
                    review_text=review_text, model_state=pieces[0] if len(pieces) == 1 else "\n".join(pieces),
                    registration=registration, own_text=whole_own)
        if not stage0 and registration is not None and registration["match"] == "unchanged":
            # The model's answers for this exact content, from the registration check under the same pack.
            # The code checks above ran again, so a claim withdrawn since registration still holds it.
            reasons += model_reasons(self.pack, prior.answers)
            v.answers = dict(prior.answers)
            v.flags = model_flags(self.pack, v.answers)
            v.urgency = urgency(self.pack, v.answers)
        elif not stage0:
            m0 = time.monotonic()
            chunks = pieces
            usage: dict = {}
            best: list[Reason] = []
            for chunk in chunks:
                answers, meta = ask_with_meta(self.client, chunk, self.pack)
                for k, val in meta.items():
                    if isinstance(val, (int, float)):
                        usage[k] = usage.get(k, 0) + val
                v.model = meta.get("model") or getattr(self.client, "served_by", None) or self.client.name
                v.model_calls += 1
                rs = model_reasons(self.pack, answers)
                reasons += rs
                # Keep the answers of the strictest piece for the check record.
                if not v.answers or _rank(rs, self.order) > _rank(best, self.order):
                    v.answers, best = answers, rs
            v.model_called = True
            v.usage = usage
            v.flags = model_flags(self.pack, v.answers)
            v.urgency = urgency(self.pack, v.answers)
            v.model_ms = int((time.monotonic() - m0) * 1000)
        if self.structured:
            v.event_date = event_date(whole_own)
            if any(r.route == self.pack.get("safety_route") for r in reasons):
                v.urgency = "safety"

        v.reasons = _dedupe(reasons)
        v.route = final_route(reasons, self.order)
        v.outcome = outcome(v.route)
        v.latency_ms = int((time.monotonic() - t0) * 1000)
        return v

    def _chunks(self, text: str) -> list[str]:
        if len(text) <= self.chunk_chars:
            return [text]
        sents = sentences(text)
        chunks, cur = [], []
        for s in sents:
            if cur and sum(len(x) + 1 for x in cur) + len(s) > self.chunk_chars:
                chunks.append(" ".join(cur))
                cur = cur[-1:]   # one sentence of overlap
            cur.append(s)
        if cur:
            chunks.append(" ".join(cur))
        return chunks


def _rank(reasons: list[Reason], order: list[str]) -> int:
    return order.index(strictest([r.route for r in reasons], order)) if reasons else 0


def _dedupe(reasons: list[Reason]) -> list[Reason]:
    seen, out = set(), []
    for r in reasons:
        k = (r.source, r.id, r.route, r.text)
        if k not in seen:
            seen.add(k)
            out.append(r)
    return out
