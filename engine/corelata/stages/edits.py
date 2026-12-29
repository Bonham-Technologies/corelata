"""A check of a report the analyst edited after delivery (CRL-168).

The analyst downloads the delivered report, edits it in Word and uploads it again. The engine
reads the edited report sentence by sentence, as a check reads any report
(`structure.split_sentences`), and aligns those sentences with the delivered report as it was
rendered (`render.outline`), so that only what changed costs a model call:

- a sentence that is a delivered claim's text is that claim: it keeps its evidence, quotes and
  review mark, and no model reads it again (origin `model`);
- a sentence that is other delivered text (a key judgment's wording, the scope note, a source
  line) stays what it was, no claim (origin `model`);
- any other sentence is the analyst's: `analyst_edited` when it takes the place of a delivered
  sentence that is gone and reads like it (`SIMILAR`), `analyst_added` otherwise. It inherits
  nothing; the structurer maps it onto a claim, and the auditor checks it.

A claim is its sentences in the analysis: a key judgment or alternative that repeats a claim
word for word is that item's wording, and its copy is the claim only when no analysis paragraph
states or lists the claim. A delivered claim whose text the writer did not put in the analysis
word for word (a paraphrase in its paragraphs, whether or not a key judgment repeats the claim)
stands on the analysis paragraphs that list it: it is carried over while none
of them misses a sentence. A key judgment or alternative resting on it does not hold it; a
rewrite of one is a new claim the item rests on as well. Sentences are matched to the delivered
paragraphs by place (`_place`), so an edit to one of two copies of a sentence is charged to the
paragraph it was made in. A delivered claim that is not carried
over has lost text, and whatever of that text is left in the analysis (in any paragraph that
listed the claim, changed or not) is checked again like the analyst's sentences (origin
`model`, with a new claim), as is delivered text the analyst moved into the analysis from
another part, so no sentence of the analyst's file is left standing for a claim that is gone.
An edited or re-checked sentence's
parent is the one delivered claim it stood for: the claim it was word for word, or the one
paraphrased claim its paragraph listed. When the paragraph listed several, which one a
sentence stood for cannot be told, and it has no parent. A delivered claim that is no sentence's
parent is removed; one a key judgment rested on is flagged.

The derived report keeps the delivered report's title, marking, key judgments, scope note,
sources, alternatives and gaps (their claim ids follow the claims), its indicators, the key
assumptions of the claims it carries over (CRL-147) and the hypotheses matrix for those claims
(CRL-149), and reads its analysis from the edited report: every paragraph, under its heading.
The sections the renders add (cited passages, incomplete stages, open findings, how the report
was produced, the counter-cases) are Corelata's own text, written as lists, and their list items
are not read; any other paragraph under their headings is the analyst's.

Pairing the analyst's sentences with the delivered sentences that are gone compares each with
each, so it is bounded (CRL-223): pairs are compared nearest first, and only `PAIR_BUDGET` of
them; past it, a sentence no compared pair matched is `analyst_added`. A caller that no longer
wants the result (a cancelled run) sets `align`'s `stop`, and the alignment ends at its next
pair."""

import difflib
import re
import threading
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field

from corelata.assumptions import Problems
from corelata.checks import engine_check_problems
from corelata.ingest.base import printable
from corelata.ingest.units import model_view
from corelata.overlap import OVERLAP_RULE
from corelata.render.outline import (
    APPENDIX_TITLE,
    CHALLENGE_TITLE,
    DEGRADATION_TITLE,
    PRODUCTION_TITLE,
    QUOTES_TITLE,
    SECTION_TITLES,
    Heading,
    Marking,
    Para,
    Title,
    build_outline,
)
from corelata.schema import (
    Alternative,
    BlockKind,
    Claim,
    EditedSentence,
    Finding,
    RemovedClaim,
    Report,
    ReportBody,
    ReportEdits,
    ReviewMark,
    Section,
    SentenceOrigin,
    Source,
    Verdict,
)
from corelata.schema.overlap import SourceOverlap
from corelata.schema.report import Paragraph
from corelata.stages.audit import ENGINE_CHECK, ENGINE_RULES
from corelata.stages.structure import norm, split_sentences
from corelata.standards.schema import ASSUMPTIONS, INDICATORS, ResolvedPack

# How alike (difflib's ratio, case set aside) a new sentence and a delivered sentence that is
# gone must be for the new one to count as the analyst's rewrite of it.
SIMILAR = 0.6
# CRL-223: the most comparing one alignment does. A comparison (`_similarity`) costs about the
# product of the two sentences' lengths: ~0.5 ms for two sentences of 22 words (~130
# characters), 1,000 new sentences against 1,000 gone was ~11 minutes. So at most PAIR_BUDGET
# pairs are compared (~1 s of CPU), a pair whose lengths' product is more than PAIR_CHARS squared
# counting as that many pairs, and a pair left out for its lengths alone (`real_quick_ratio`)
# counting as one, so the loop itself is bounded too. Nothing cheaper rules a pair out in
# advance: a filter on shared words or character n-grams is no bound on difflib's ratio
# ("aXbXcXd" and "aYbYcYd" share no two characters in a row and score 0.57; a typo in every
# word leaves no word shared), and the bound on shared characters (`quick_ratio`) passes ~86%
# of unrelated English sentences. Past the budget, a sentence not yet paired is `analyst_added`
# (`_nearest_first` says which pairs come first); `_sentences` draws on the same budget.
PAIR_BUDGET = 2_000
PAIR_CHARS = 150
# The sections every render adds after the report's own: never the analyst's text to check.
GENERATED = frozenset(
    {QUOTES_TITLE, DEGRADATION_TITLE, APPENDIX_TITLE, PRODUCTION_TITLE, CHALLENGE_TITLE}
)
# The template's own sections in every pack; the analysis is read from every other heading.
# CRL-147: the optional `assumptions` and `indicators` sections are the template's only in a pack
# that lists them (`template_headings`), so a writer's own analysis section headed "Indicators"
# or "Key assumptions" in any other pack is analysis.
OPTIONAL_SECTIONS = (ASSUMPTIONS, INDICATORS)
TEMPLATE_HEADINGS = frozenset(
    title for section, title in SECTION_TITLES.items() if section not in OPTIONAL_SECTIONS
)
_NUMBERED = re.compile(r"^\d+\.\s+")
# A sentence ending in its paragraph's source reference numbers, as a DOCX re-read joins them
# (`_sentences` says when they are set aside).
_TRAILING_REFS = re.compile(r"^(.*[.!?\"'”’)\]])(\d+(?:,\d+)*)$")


@dataclass(frozen=True)
class DeliveredRun:
    """The run whose report the analyst edited, as the check reads it: its delivered report,
    its last audit's findings, its review marks (in the order they were made) and its source
    overlap (CRL-277, `schema.overlap.overlap_of`; None when it recorded none)."""

    run_id: str
    report: Report
    findings: list[Finding] = field(default_factory=list)
    review_marks: list[ReviewMark] = field(default_factory=list)
    overlap: SourceOverlap | None = None


@dataclass(frozen=True)
class _Block:
    """A paragraph or list item of the delivered render, as canonical sentences."""

    # "para" for a paragraph of the analysis, "template" for one of the template's own sections
    # (the scope note), or the role of the list it is in ("key_judgments", "alternatives", …)
    role: str
    index: int  # its position in that list
    claim_ids: tuple[str, ...]
    sentences: tuple[str, ...]
    refs: str = ""  # the reference numbers the render wrote after it ("1,3"), if any


@dataclass(frozen=True)
class _Sentence:
    text: str  # canonical: whitespace collapsed, the render's reference numbers set aside
    unit: int  # the edited report's (visible) unit it is in
    heading: str  # the heading it is under, its number set aside; "" before any


@dataclass
class _Delivered:
    blocks: list[_Block] = field(default_factory=list)
    lines: dict[str, str] = field(default_factory=dict)  # a rendered line -> its canonical text
    sentences: dict[str, str] = field(default_factory=dict)  # rendered sentence -> canonical
    other: set[str] = field(default_factory=set)  # render text outside the outline (HTML footer)
    footer: set[str] = field(default_factory=set)  # the lines of that text


def _variants(
    lead: str, text: str, refs: tuple[int, ...], ids: tuple[str, ...], number: int | None
) -> set[str]:
    """The ways a renderer writes one paragraph or item (DOCX, Markdown, HTML; with claim ids
    or without), whitespace collapsed."""
    tails = {""}
    if refs:
        csv = ",".join(map(str, refs))
        tails |= {csv, f"^{csv}^"}
    if ids:
        shown = ", ".join(ids)
        tails |= {f"{t} {shown}" for t in tails} | {f"{t} ^[{shown}]" for t in tails}
    heads = {"", f"{number}. "} if number is not None else {"", "• ", "- "}
    bodies = {f"{lead} {text}", f"**{lead}** {text}"} if lead else {text}
    return {norm(h + b + t) for h in heads for b in bodies for t in tails}


def template_headings(pack: ResolvedPack) -> frozenset[str]:
    """The headings of the template's own sections in the delivered report rendered with `pack`
    (the delivered run's pack as snapshotted, not a check's `for_check` copy)."""
    order = pack.template.section_order
    return TEMPLATE_HEADINGS | {SECTION_TITLES[s] for s in OPTIONAL_SECTIONS if s in order}


def _html_footer(report: Report) -> str:
    """The line the HTML render ends with (`render/templates/report.html.j2`), outside the
    outline: Corelata's text, never the analyst's."""
    meta = report.metadata
    profile = f" · profile {meta.profile}" if meta.profile else ""
    status = meta.status.value if meta.status else "unknown"
    return norm(
        f"Corelata run {meta.run_id or '-'} · pack {meta.pack_name} {meta.pack_hash}{profile}"
        f" · status {status} · iteration {meta.iteration}"
    )


def _delivered(
    report: Report, pack: ResolvedPack, sources: list[Source], headings: frozenset[str]
) -> _Delivered:
    out = _Delivered()
    footer = _html_footer(report)
    out.lines[footer] = footer
    out.footer.add(footer)
    out.other.update(split_sentences(footer))
    generated = template = False
    seen: Counter[str] = Counter()
    for block in build_outline(report, pack, sources):
        if isinstance(block, Heading):
            generated = block.text in GENERATED
            template = block.text in headings
            continue
        if isinstance(block, Marking | Title) or generated:
            continue
        if isinstance(block, Para):
            role = "template" if template else "para"
            items = [(role, "", block.text, block.refs, block.claim_ids, None)]
        else:
            items = [
                (block.role, i.lead, i.text, i.refs, i.claim_ids, n if block.numbered else None)
                for n, i in enumerate(block.items, start=1)
            ]
        for role, lead, text, refs, ids, number in items:
            canonical = norm(f"{lead} {text}" if lead else text)
            parts = split_sentences(canonical)
            csv = ",".join(map(str, refs))
            out.blocks.append(_Block(role, seen[role], tuple(ids), tuple(parts), csv))
            seen[role] += 1
            for variant in _variants(lead, text, refs, ids, number):
                out.lines.setdefault(variant, canonical)
                shown = split_sentences(variant)
                if len(shown) == len(parts):
                    for a, b in zip(shown, parts, strict=True):
                        out.sentences.setdefault(a, b)
    return out


def _sentences(text: str, delivered: _Delivered, budget: "_Budget") -> list[str]:
    """The sentences of a paragraph the analyst changed. A sentence as a render wrote it is that
    delivered sentence. Word keeps a paragraph's reference numbers (a superscript, read back as
    digits) after whatever the analyst typed before them, so digits after the paragraph's last
    stop are set aside only when they are the reference numbers of the delivered paragraph this
    one is an edit of: one with those numbers that shares a sentence with it or whose last
    sentence reads like its last. Any other digits ("rose by 4.1") are the analyst's text, and so
    are they once the pair budget is spent (`PAIR_BUDGET`): the sentence is then checked again."""
    raw = split_sentences(text)
    parts = [delivered.sentences.get(s, s) for s in raw]
    # only the last sentence can end in them: no sentence ends at a stop with digits glued to it
    m = _TRAILING_REFS.match(raw[-1]) if parts[-1] == raw[-1] else None
    if m is None:
        return parts
    body, tail, others = m.group(1), m.group(2), set(parts[:-1])
    if any(
        b.refs == tail
        and (
            others & set(b.sentences)
            or (budget.similarity(body, b.sentences[-1]) or 0.0) >= SIMILAR
        )
        for b in delivered.blocks
        if b.sentences
    ):
        parts[-1] = body
    return parts


def _read(
    report: Source, markings: list[str], delivered: _Delivered, budget: "_Budget"
) -> list[_Sentence]:
    """The edited report's sentences in order: every visible unit's but headings, a line that is
    only a handling marking, the HTML render's footer line, and the list items of the sections
    the renders add (`GENERATED`).
    The renders write those sections as lists only, so any other unit under one of their headings
    (a paragraph typed below the last of them) is the analyst's and is read."""
    marking = {norm(m) for m in markings}
    out: list[_Sentence] = []
    heading, generated = "", False
    for i, unit in enumerate(report.units):
        text = norm(unit.text)
        if unit.kind is BlockKind.HEADING:
            heading = _NUMBERED.sub("", text)
            generated = heading in GENERATED
            continue
        if (
            (generated and unit.kind is BlockKind.LIST_ITEM)
            or not text
            or text in marking
            or (text in delivered.lines and delivered.lines[text] in delivered.footer)
        ):
            continue
        if text in delivered.lines:  # a paragraph left as delivered
            parts = split_sentences(delivered.lines[text])
        else:
            parts = _sentences(text, delivered, budget)
        out += [_Sentence(p, i, heading) for p in parts if p]
    return out


def _similarity(a: str, b: str) -> float:
    matcher = difflib.SequenceMatcher(None, a.casefold(), b.casefold(), autojunk=False)
    return matcher.ratio() if matcher.real_quick_ratio() >= SIMILAR else 0.0


class AlignmentCancelled(Exception):
    """`align`'s caller set its `stop`: the result is not wanted (a cancelled run)."""


@dataclass
class _Budget:
    """What one alignment has left of `PAIR_BUDGET`, in pairs of up to `PAIR_CHARS` characters,
    and its caller's stop signal."""

    left: int
    stop: threading.Event | None

    def similarity(self, a: str, b: str) -> float | None:
        """`_similarity(a, b)` while the budget lasts; None, the pair not compared, once a pair
        does not fit in what is left, and from then on. Raises `AlignmentCancelled` once `stop`
        is set."""
        if self.stop is not None and self.stop.is_set():
            raise AlignmentCancelled
        la, lb = len(a.casefold()), len(b.casefold())
        # `real_quick_ratio`, as `_similarity` reads it: a pair its lengths alone rule out costs
        # one, whatever its lengths, since it is never compared
        compared = 2.0 * min(la, lb) / (la + lb) >= SIMILAR if la + lb else True
        cost = max(1, la * lb // PAIR_CHARS**2) if compared else 1
        if cost > self.left:
            self.left = 0
            return None
        self.left -= cost
        return _similarity(a, b)


def _nearest_first(rows: int, cols: int) -> Iterator[tuple[int, int]]:
    """Every (row, column) pair once, the ones nearest the diagonal first: row r's own column is
    where its share of the rows falls among the columns, and each row's columns come in turn
    outward from it. With the new sentences as rows and the gone ones as columns, both in their
    report's order, a rewrite that stays where its sentence was is compared before any other
    pair, so the budget goes to the likeliest pairs and to every new sentence alike."""
    own = [r * cols // rows for r in range(rows)]
    for d in range(cols):
        for r in range(rows):
            if own[r] + d < cols:
                yield r, own[r] + d
            if d and own[r] - d >= 0:
                yield r, own[r] - d


def _place(
    blocks: list[_Block], sentences: list[_Sentence], headings: frozenset[str]
) -> tuple[dict[int, int], list[tuple[str, _Block]]]:
    """Which delivered block each sentence of the edited report stands in (a position -> the
    block's index), and the delivered sentences that are gone, each with its block. Counted and
    by place, so a sentence the render wrote twice goes to the block whose copy it is:

    - an analysis paragraph looks for its sentences in the analysis, any other block under the
      template's own headings;
    - each block first takes its sentences from the one paragraph (unit) of the edited report
      that is most like it, a paragraph left as delivered before any other, so an edit to one
      copy of a sentence is missed by the paragraph it was made in;
    - what a block still lacks it takes from what is left on its own side (a sentence moved to
      another paragraph, a paragraph split in two), then from the other side, the analysis
      paragraphs last: a sentence the analyst deleted from a paragraph is missed there even when
      the same words stand elsewhere."""
    keys = [s.text for s in sentences]
    template = [s.heading in headings for s in sentences]
    units: dict[int, list[int]] = {}
    for i, s in enumerate(sentences):
        units.setdefault(s.unit, []).append(i)
    need = [list(b.sentences) for b in blocks]
    free = set(range(len(keys)))
    block_of: dict[int, int] = {}

    def take(b: int, positions: list[int]) -> None:
        for i in positions:
            if i in free and keys[i] in need[b]:
                need[b].remove(keys[i])
                free.discard(i)
                block_of[i] = b

    counted = {u: Counter(keys[i] for i in at) for u, at in units.items()}
    # a sentence -> the units that have it: only those can share a sentence with a block, so
    # blocks and units are not compared each with each (CRL-223)
    holding: dict[str, list[int]] = {}
    for u, count in counted.items():
        for key in count:
            holding.setdefault(key, []).append(u)
    alike = []
    for b, block in enumerate(blocks):
        wanted = Counter(block.sentences)
        for u in dict.fromkeys(u for key in wanted for u in holding.get(key, ())):
            at = units[u]
            shared = sum((wanted & counted[u]).values())
            if shared and template[at[0]] == (block.role != "para"):
                alike.append((wanted != counted[u], -shared, b, u))
    matched: set[int] = set()
    for _, _, b, u in sorted(alike):
        if b not in matched and u in counted:
            matched.add(b)
            del counted[u]
            take(b, units[u])
    everywhere = list(range(len(keys)))
    for b, block in enumerate(blocks):
        take(b, [i for i in everywhere if template[i] == (block.role != "para")])
    order = sorted(range(len(blocks)), key=lambda b: blocks[b].role == "para")
    for b in order:
        take(b, everywhere)
    return block_of, [(s, blocks[b]) for b in order for s in need[b]]


@dataclass
class Alignment:
    """How the edited report's sentences line up with the delivered report (see the module)."""

    report: Source  # the edited report's visible units
    sentences: list[_Sentence]
    template_headings: frozenset[str]  # the delivered pack's (`template_headings`)
    delivered: DeliveredRun
    claim_at: list[str | None]  # the carried delivered claim each sentence is, if any
    new: list[int]  # the positions of the analyst's sentences, in order
    edited: set[int]  # those of them that took the place of a delivered sentence
    recheck: list[int]  # delivered sentences checked again: the claim they stood in is gone
    # an edited or re-checked sentence's position -> the one delivered claim it stands for
    parents: dict[int, str | None]
    carried: list[str]  # delivered claims kept, in the delivered order
    replaced: dict[str, list[int]]  # a delivered claim -> the sentences that took its place
    removed: list[str]
    to_judgment: dict[int, list[int]]  # a key judgment -> the sentences that rewrote its text
    to_alternative: dict[int, list[int]]
    anchors: dict[str, int]  # a carried claim -> the position it is shown at
    paragraph_claims: dict[int, list[str]]  # a unit -> the carried paraphrased claims it shows

    @property
    def to_check(self) -> list[int]:
        """The sentences the structurer maps and the auditor reads: the analyst's and those
        checked again, in the report's order."""
        return sorted([*self.new, *self.recheck])

    def new_report(self) -> Source:
        """The sentences to check as a report of their own, one unit each with the flags of the
        unit it came from: what the structurer is given, so no other sentence reaches it."""
        units = [
            self.report.units[self.sentences[i].unit].model_copy(
                update={"id": f"u{k}", "text": self.sentences[i].text, "kind": BlockKind.PARAGRAPH}
            )
            for k, i in enumerate(self.to_check, start=1)
        ]
        return self.report.model_copy(update={"units": units})


def align(
    report: Source,
    delivered: DeliveredRun,
    pack: ResolvedPack,
    sources: list[Source],
    *,
    stop: threading.Event | None = None,
) -> Alignment:
    """Align the edited `report` with the delivered report, rendered with `pack` and the run's
    `sources` as the analyst received it. Pure: no model is called. Comparing sentences is bounded
    by `PAIR_BUDGET`; once `stop` is set, the next comparison raises `AlignmentCancelled`."""
    [report] = model_view([report])
    # The render leaves control characters out (`printable`, CRL-307) and the delivered claims keep
    # them, as does an HTML or Markdown file exported before that: compared as the render writes.
    report = report.model_copy(
        update={"units": [u.model_copy(update={"text": printable(u.text)}) for u in report.units]}
    )
    headings = template_headings(pack)
    shown = _delivered(delivered.report, pack, sources, headings)
    budget = _Budget(PAIR_BUDGET, stop)
    sentences = _read(report, pack.lexicon.handling_markings, shown, budget)
    keys = [s.text for s in sentences]
    pool = {s for b in shown.blocks for s in b.sentences} | shown.other
    claims = [c.model_copy(update={"text": printable(c.text)}) for c in delivered.report.claims]
    paragraphs = [b for b in shown.blocks if b.role == "para"]
    listing = {c.id: [b for b in paragraphs if c.id in b.claim_ids] for c in claims}
    block_of, missing = _place(shown.blocks, sentences, headings)
    broken = {b for _, b in missing}
    # Where a delivered claim stands. One whose text the analysis has word for word is its
    # sentences there (`in_analysis`); a copy of them under one of the template's headings (a key
    # judgment that repeats the claim) is that item's wording, not the claim. Any other claim an
    # analysis paragraph lists stands on the paragraphs that list it, whether the writer
    # paraphrased it or its only word-for-word copy is a key judgment or an alternative: those
    # items rest on it and do not hold it (a rewrite of one is read as a new claim the item rests
    # on as well: `to_judgment`, `to_alternative`). Only a claim no paragraph lists or states is
    # its word-for-word copy elsewhere.
    in_analysis = {s for b in paragraphs for s in b.sentences}
    verbatim: dict[str, list[str]] = {}  # the claims that are their own sentences
    anywhere: set[str] = set()  # those of them with no copy in the analysis
    for c in claims:
        parts = split_sentences(c.text)
        if parts and all(p in in_analysis for p in parts):
            verbatim[c.id] = parts
        elif parts and not listing[c.id] and all(p in pool for p in parts):
            verbatim[c.id] = parts
            anywhere.add(c.id)
    template = [s.heading in headings for s in sentences]

    claim_at: list[str | None] = [None] * len(keys)
    for c in claims:  # a claim written word for word: its sentences, consecutive
        parts = verbatim.get(c.id)
        if parts is None:
            continue
        n = len(parts)

        def elsewhere(i: int, cid: str = c.id, n: int = n) -> bool:
            """Not the copy in a delivered block that lists the claim: used after one that is."""
            held = (block_of.get(j) for j in range(i, i + n))
            return not all(h is not None and cid in shown.blocks[h].claim_ids for h in held)

        starts = [
            i
            for i in range(len(keys) - n + 1)
            if keys[i : i + n] == parts and (c.id in anywhere or not any(template[i : i + n]))
        ]
        for i in sorted(starts, key=elsewhere):
            if all(a is None for a in claim_at[i : i + n]):
                claim_at[i : i + n] = [c.id] * n
                break
    new = [i for i, k in enumerate(keys) if claim_at[i] is None and k not in pool]
    carried_set = {a for a in claim_at if a is not None}
    for c in claims:  # a claim its paragraphs hold: no paragraph that lists it misses a sentence
        if c.id not in verbatim and not any(b in broken for b in listing[c.id]):
            carried_set.add(c.id)
    carried = [c.id for c in claims if c.id in carried_set]
    # Each new sentence with each gone one, nearest first in the delivered order, while the budget
    # lasts. Within it every pair is compared, so the pairing is the full comparison's.
    place = {id(b): i for i, b in enumerate(shown.blocks)}
    gone = sorted(range(len(missing)), key=lambda k: (place[id(missing[k][1])], k))
    scored: list[tuple[float, int, int]] = []
    for r, c in _nearest_first(len(new), len(gone)):
        n, k = new[r], gone[c]
        score = budget.similarity(keys[n], missing[k][0])
        if score is None:
            break
        if score >= SIMILAR:
            scored.append((-score, n, k))
    scored.sort()
    paired: dict[int, int] = {}
    taken_gone: set[int] = set()
    for _, n, k in scored:
        if n not in paired and k not in taken_gone:
            paired[n] = k
            taken_gone.add(k)

    # The delivered claims that are not carried, and the text they stood on: a claim written word
    # for word stood on its sentences; a paraphrased one on the analysis paragraphs that list it.
    lost_parts: dict[str, list[str]] = {}  # a sentence -> the lost claims it was word for word
    for c in claims:
        if c.id in verbatim and c.id not in carried_set:
            for part in verbatim[c.id]:
                lost_parts.setdefault(part, []).append(c.id)

    def lost_paraphrases(block: _Block) -> list[str]:
        return [
            cid
            for cid in dict.fromkeys(block.claim_ids)
            if cid in listing and cid not in verbatim and cid not in carried_set
        ]

    def owner(sentence: str, blocks: list[_Block]) -> str | None:
        """The one lost delivered claim a sentence of these blocks stood for: the claim it was
        word for word, else the one paraphrased claim the analysis paragraphs among them list.
        None when there is none, or when they list several: which one the sentence stood for
        cannot be told."""
        if sentence in lost_parts:
            return lost_parts[sentence][0]
        ids = list(
            dict.fromkeys(cid for b in blocks if b.role == "para" for cid in lost_paraphrases(b))
        )
        return ids[0] if len(ids) == 1 else None

    parents: dict[int, str | None] = {}
    to_judgment: dict[int, list[int]] = {}
    to_alternative: dict[int, list[int]] = {}
    for n in new:
        if n not in paired:
            continue
        sentence, block = missing[paired[n]]
        parents[n] = owner(sentence, [block])
        if block.role == "key_judgments":
            to_judgment.setdefault(block.index, []).append(n)
        elif block.role == "alternatives":
            to_alternative.setdefault(block.index, []).append(n)
    # A delivered sentence of the analysis that stood in a claim that is gone (one cut short, or
    # a paraphrased one its paragraph listed) is checked again: no claim stands for it any more.
    # So is one in every paragraph that listed a lost paraphrased claim, the ones the analyst left
    # as delivered too, and delivered text that is no analysis paragraph's (a key judgment's
    # wording the analyst typed into the analysis): it stood for no claim where it is now. A
    # sentence that is a carried claim's text, wherever it is, is that claim's and is not.
    verbatim_text = {p for parts in verbatim.values() for p in parts}
    verbatim_text |= {p for c in claims if c.id in carried_set for p in split_sentences(c.text)}
    taken = set(new)
    recheck: list[int] = []
    for i, k in enumerate(keys):
        if claim_at[i] is not None or i in taken or template[i]:
            continue
        at = block_of.get(i)
        blocks = [shown.blocks[at]] if at is not None and shown.blocks[at].role == "para" else []
        lost = lost_parts.get(k, [])
        if blocks and norm(report.units[sentences[i].unit].text) in shown.lines:
            # in a paragraph left as delivered: only a claim that paragraph listed
            lost = [c for c in lost if c in blocks[0].claim_ids]
        orphan = not blocks and k not in verbatim_text
        if lost or orphan or any(lost_paraphrases(b) for b in blocks):
            recheck.append(i)
            parents[i] = owner(k, blocks) if lost or not orphan else None
    replaced: dict[str, list[int]] = {}
    for i in sorted(parents):
        if (parent := parents[i]) is not None:
            replaced.setdefault(parent, []).append(i)
    removed = [c.id for c in claims if c.id not in carried_set and c.id not in replaced]

    anchors: dict[str, int] = {}
    paragraph_claims: dict[int, list[str]] = {}
    for i, cid in enumerate(claim_at):
        if cid is not None:
            anchors.setdefault(cid, i)
    for cid in carried:
        if cid in verbatim:
            continue
        # shown where the paragraphs that list it are, else where an item that rests on it is
        at = [i for i in sorted(block_of) if shown.blocks[block_of[i]] in listing[cid]]
        own = {s for b in shown.blocks if cid in b.claim_ids for s in b.sentences}
        first = at or [i for i, k in enumerate(keys) if k in own]
        anchors[cid] = first[0] if first else len(keys)
        for unit in dict.fromkeys(sentences[i].unit for i in at):
            paragraph_claims.setdefault(unit, []).append(cid)
    return Alignment(
        report=report,
        sentences=sentences,
        template_headings=headings,
        delivered=delivered,
        claim_at=claim_at,
        new=new,
        edited=set(paired),
        recheck=recheck,
        parents=parents,
        carried=carried,
        replaced=replaced,
        removed=removed,
        to_judgment=to_judgment,
        to_alternative=to_alternative,
        anchors=anchors,
        paragraph_claims=paragraph_claims,
    )


def new_claim_ids(taken: set[str], count: int) -> list[str]:
    """`count` claim ids for the analyst's sentences (e1, e2, …), none the delivered report
    uses."""
    out: list[str] = []
    n = 0
    while len(out) < count:
        n += 1
        if f"e{n}" not in taken:
            out.append(f"e{n}")
    return out


@dataclass(frozen=True)
class Derived:
    """What a check of an edited report delivers and audits."""

    body: ReportBody  # the edited report: carried claims and the analyst's
    delta: ReportBody  # only the analyst's claims, what the auditor reads
    edits: ReportEdits
    review_marks: list[ReviewMark]  # the carried claims' marks, in the order they were made


def _mapped(ids: list[str], a: Alignment, new_id: dict[int, str], extra: list[int]) -> list[str]:
    out: list[str] = []
    for cid in ids:
        if cid in a.carried:
            out.append(cid)
        else:
            out += [new_id[n] for n in a.replaced.get(cid, [])]
    out += [new_id[n] for n in extra]
    return list(dict.fromkeys(out))


def _analysis(a: Alignment, new_id: dict[int, str], only_new: bool = False) -> list[Section]:
    """The edited report's analysis: every paragraph (unit) outside the template's own sections,
    its text as the edited report has it, under its heading, with the claims it holds (none for
    one that is only a second copy of a carried claim's sentence, or delivered text that listed
    none). `only_new`: only the sentences checked anew (`new_id`), each paragraph cut to them,
    for the auditor."""
    units: dict[int, list[int]] = {}
    for i, s in enumerate(a.sentences):
        if not only_new or i in new_id:
            units.setdefault(s.unit, []).append(i)
    sections: list[Section] = []
    for unit, positions in units.items():
        heading = a.sentences[positions[0]].heading
        if heading in a.template_headings:
            continue
        ids = [a.claim_at[i] or new_id.get(i) for i in positions]
        ids += [] if only_new else a.paragraph_claims.get(unit, [])
        claim_ids = list(dict.fromkeys(c for c in ids if c is not None))
        paragraph = Paragraph(
            text=" ".join(a.sentences[i].text for i in positions), claim_ids=claim_ids
        )
        if sections and sections[-1].heading == heading:
            sections[-1].paragraphs.append(paragraph)
        else:
            sections.append(Section(heading=heading, paragraphs=[paragraph]))
    return sections


def _only(ids: list[str], keep: set[str]) -> list[str]:
    return [c for c in ids if c in keep]


def _without(value: object, drop: set[str]) -> object:
    """`value` (a dumped report part) with every sentence in `drop` taken out of its strings."""
    if isinstance(value, str):
        parts = split_sentences(value)
        return " ".join(p for p in parts if p not in drop) if drop & set(parts) else value
    if isinstance(value, list):
        return [_without(v, drop) for v in value]
    if isinstance(value, dict):
        return {k: _without(v, drop) for k, v in value.items()}
    return value


def derive(a: Alignment, structured: ReportBody | None) -> Derived:
    """The derived report from the alignment and the structurer's claims for the sentences to
    check (`structured`, in the order of `a.to_check`; None when there are none)."""
    delivered = a.delivered.report
    taken = {c.id for c in delivered.claims}
    to_check = a.to_check
    ids = new_claim_ids(taken, len(to_check))
    new_id = dict(zip(to_check, ids, strict=True))
    mapped = list(structured.claims) if structured is not None else []
    new_claims = {
        n: c.model_copy(update={"id": new_id[n]}) for n, c in zip(to_check, mapped, strict=True)
    }
    by_id = {c.id: c for c in delivered.claims}
    order = {cid: i for i, cid in enumerate(c.id for c in delivered.claims)}
    end = len(a.sentences)
    placed = [(a.anchors.get(cid, end), 0, order[cid], by_id[cid]) for cid in a.carried]
    placed += [(n, 1, 0, c) for n, c in new_claims.items()]
    claims: list[Claim] = [p[3] for p in sorted(placed, key=lambda p: p[:3])]
    base = delivered.model_dump(exclude={"metadata"})
    carried = set(a.carried)
    body = ReportBody.model_validate(
        base
        | {
            "claims": [c.model_dump() for c in claims],
            "key_judgments": [
                kj.model_copy(
                    update={"claim_ids": _mapped(kj.claim_ids, a, new_id, a.to_judgment.get(k, []))}
                ).model_dump()
                for k, kj in enumerate(delivered.key_judgments)
            ],
            "alternatives": [
                alt.model_copy(
                    update={
                        "claim_ids": _mapped(alt.claim_ids, a, new_id, a.to_alternative.get(k, [])),
                        # CRL-149: the matrix keeps the claims it carries over
                        "consistent": _only(alt.consistent, carried),
                        "inconsistent": _only(alt.inconsistent, carried),
                    }
                ).model_dump()
                for k, alt in enumerate(delivered.alternatives)
            ],
            "main_judgment_evidence": None
            if delivered.main_judgment_evidence is None
            else {
                "consistent": _only(delivered.main_judgment_evidence.consistent, carried),
                "inconsistent": _only(delivered.main_judgment_evidence.inconsistent, carried),
            },
            "changes_from_previous": [
                ch.model_copy(
                    update={"claim_ids": _mapped(ch.claim_ids, a, new_id, [])}
                ).model_dump()
                for ch in delivered.changes_from_previous
            ],
            "analysis": [s.model_dump() for s in _analysis(a, new_id)],
            # CRL-147: an assumption's entry goes with its claim
            "assumptions": [
                entry.model_dump() for entry in delivered.assumptions if entry.claim_id in a.carried
            ],
        }
    )
    fresh = set(ids)
    delta = body.model_copy(
        update={
            "claims": [c for c in body.claims if c.id in fresh],
            "key_judgments": [
                kj.model_copy(update={"claim_ids": _only(kj.claim_ids, fresh)})
                for kj in body.key_judgments
                if _only(kj.claim_ids, fresh)
            ],
            "analysis": _analysis(a, new_id, only_new=True),
            "alternatives": [
                Alternative(
                    hypothesis=alt.hypothesis,
                    assessment=alt.assessment,
                    claim_ids=_only(alt.claim_ids, fresh),
                )
                for alt in body.alternatives
                if _only(alt.claim_ids, fresh)
            ],
            "changes_from_previous": [
                ch.model_copy(update={"claim_ids": _only(ch.claim_ids, fresh)})
                for ch in body.changes_from_previous
                if _only(ch.claim_ids, fresh)
            ],
            # CRL-147: no new claim has an entry, and the numbers name the whole report's items
            "assumptions": [],
            "indicators": [],
            # CRL-149: the matrix weighs the whole report's claims, as the numbers above
            "main_judgment_evidence": None,
        }
    )
    # The delivered text the delta keeps for context (title, key judgments, scope note, sources,
    # alternatives, gaps) holds no sentence of a carried claim: the auditor reads none of them.
    unchanged = {p for c in body.claims if c.id not in fresh for p in split_sentences(c.text)}
    context = _without(delta.model_dump(exclude={"claims"}), unchanged)
    assert isinstance(context, dict)
    delta = ReportBody.model_validate(context | {"claims": [c.model_dump() for c in delta.claims]})
    in_judgments = {cid for kj in delivered.key_judgments for cid in kj.claim_ids}
    analysts = set(a.new)
    sentences = []
    for i, s in enumerate(a.sentences):
        if i in new_id:
            if i in a.edited:
                origin = SentenceOrigin.ANALYST_EDITED
            elif i in analysts:
                origin = SentenceOrigin.ANALYST_ADDED
            else:  # a delivered sentence checked again
                origin = SentenceOrigin.MODEL
            sentences.append(
                EditedSentence(
                    text=s.text,
                    origin=origin,
                    claim_id=new_id[i],
                    parent_claim_id=a.parents.get(i),
                )
            )
        else:
            cid = a.claim_at[i]
            sentences.append(
                EditedSentence(
                    text=s.text, origin=SentenceOrigin.MODEL, claim_id=cid, parent_claim_id=cid
                )
            )
    edits = ReportEdits(
        unchanged=len(a.carried),
        edited=len(a.edited),
        added=len(a.new) - len(a.edited),
        removed=len(a.removed),
        sentences=sentences,
        removed_claims=[
            RemovedClaim(claim_id=cid, text=by_id[cid].text, key_judgment=cid in in_judgments)
            for cid in a.removed
        ],
    )
    kept = set(a.carried)
    marks = [m for m in a.delivered.review_marks if m.claim_id in kept]
    return Derived(body=body, delta=delta, edits=edits, review_marks=marks)


CARRIED_ONLY_REMOVED = (
    "carried from the delivered report's audit, which failed it only for claims the analyst "
    "removed or rewrote: {ids}"
)
CARRIED_CHECK_ONLY = (
    "carried from the delivered report's audit, which failed it only on the rule's engine check; "
    "the engine checks the edited report again"
)
CARRIED_OVERLAP_ONLY = (
    "carried from the delivered report's audit, which failed it only on the engine's source "
    "overlap check; the engine checks the edited report again"
)


def _only_the_checks(finding: Finding, checked: tuple[Problems, str] | None) -> bool:
    """Whether `finding`'s evidence is exactly its rule's engine-check problems, as the engine
    wrote them on the delivered report (`stages.audit._own_finding`)."""
    if checked is None or not checked[0].problems:
        return False
    return finding.evidence == ENGINE_CHECK + "; ".join(checked[0].problems)


def merge_findings(
    pack: ResolvedPack,
    audited: list[Finding] | None,
    delivered: list[Finding],
    carried: set[str],
    delivered_body: ReportBody | None = None,
    sources: list[Source] | None = None,
) -> list[Finding]:
    """One finding per rule for the edited report, before the engine's own checks: the audit of
    the analyst's sentences (`audited`, None when there was none) and the delivered report's
    last audit, which stands for every claim carried over. A failure of either stands (the
    delivered one with only the carried claims it named); then a pass or attestation of the
    analyst's sentences; then the delivered verdict. A delivered failure that named only claims
    the analyst removed or rewrote no longer stands; without an audit of their replacements the
    rule reads not applicable. Nor does one only a pack's engine check made (CRL-217): the engine
    checks the edited report again and fails the rule if the problem is still there. On a rule the
    engine fails itself (`ENGINE_RULES`) that is a failure whose evidence is exactly the check's
    problems on the delivered report (`delivered_body`) and its `sources`; one naming the
    engine's own stands. Nor does the engine's source overlap failure (CRL-277), whose severity
    under `overlap_check: warn` is minor, not the rule's: the engine checks the edited report
    again against the delivered run's overlap, at the severity the profile gives it."""
    pack_checks = (
        engine_check_problems(pack, delivered_body, sources) if delivered_body is not None else {}
    )
    fresh = {f.rule_id: f for f in audited or []}
    old = {f.rule_id: f for f in delivered}
    out: list[Finding] = []
    for rule in pack.rules:
        d, p = fresh.get(rule.id), old.get(rule.id)
        if p is not None:
            p = p.model_copy(
                update={
                    "severity": rule.severity.value,
                    "route_to": rule.route_to.value,
                    "iteration": 0,
                }
            )
        stale = p is not None and bool(p.claim_ids) and not set(p.claim_ids) & carried
        check_only = (  # a failure the rule's engine check alone made, not the engine's own
            p is not None
            and rule.engine_check is not None
            and p.verdict is Verdict.FAIL
            and p.evidence.startswith(ENGINE_CHECK)
            and (rule.id not in ENGINE_RULES or _only_the_checks(p, pack_checks.get(rule.id)))
        )
        overlap_only = (  # CRL-277: a failure the source overlap check alone made
            p is not None
            and rule.id == OVERLAP_RULE
            and p.verdict is Verdict.FAIL
            and p.evidence.startswith(ENGINE_CHECK)
        )
        stale = stale or check_only or overlap_only
        if d is not None and d.verdict is Verdict.FAIL:
            out.append(d)
        elif p is not None and p.verdict is Verdict.FAIL and not stale:
            out.append(p.model_copy(update={"claim_ids": _only(p.claim_ids, carried)}))
        elif d is not None and (d.verdict is not Verdict.NOT_APPLICABLE or p is None or stale):
            out.append(d)
        elif p is not None and p.verdict is Verdict.FAIL:  # stale, and nothing audited instead
            out.append(
                p.model_copy(
                    update={
                        "verdict": Verdict.NOT_APPLICABLE,
                        "evidence": CARRIED_CHECK_ONLY
                        if check_only
                        else CARRIED_OVERLAP_ONLY
                        if overlap_only
                        else CARRIED_ONLY_REMOVED.format(ids=", ".join(p.claim_ids)),
                        "claim_ids": [],
                        "cited_units": [],
                        "recommendation": "",
                    }
                )
            )
        elif p is not None:
            out.append(p)
    return out
