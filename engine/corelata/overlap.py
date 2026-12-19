"""Source overlap (CRL-277): sources that repeat each other's passages, as in circular reporting,
where two outlets print one wire story and a report counts them as two sources.

At the start of a report run with two or more sources the engine compares their passages with
no model call. A passage is one source unit, its hidden units excepted (CRL-137); one of fewer
than `MIN_WORDS` words is not compared. Its text is read under NFKC, case-folded and split into
words; each run of `SHINGLE` words is hashed (BLAKE2b, 64 bits), and the passage keeps the
`SKETCH` lowest hashes (a bottom-k sketch). An inverted index from hash to passages finds the
pairs of passages of different sources that share a hash; each hash lists at most its first
`POSTINGS` passages, so the work is bounded by passages × `SKETCH` × `POSTINGS` however common a
phrase is, and a passage repeated by 40 sources still meets the first 32 of them. Two passages
match when the shorter one's 4-word runs are at least `PAIR_CONTAINMENT` in the other (exact
when both have at most `SKETCH` runs, else estimated from the bottom-k of their sketches'
union): containment rather than resemblance, so a copy with one word in ten changed (about 60%
of its runs kept) still matches, and a paragraph quoted inside a longer one does too. Two
sources overlap when their matched passages make up at least `SOURCE_SHARE` of the passages
compared of the source with fewer of them (of either, when both have as many); sources joined by
overlapping pairs, directly or through one another, form one group.

Past `MAX_PASSAGES` passages in all, each source's first `MAX_PASSAGES // sources` are compared
and the report names the cut among its degradations, as a pattern check cut short does
(CRL-256).

The gate, the writer and the auditor read the groups (`source_overlap`). The engine's finding
(`overlap_problems`) is on the pack's corroboration rule, `OVERLAP_RULE`: a key judgment at high
confidence whose claims cite two or more sources, all of one group, rests on what may be a single
origin. The profile's `overlap_check` says what it does: `warn` (the default) fails the rule at
minor, which the Audit tab shows and which sends nothing back to the writer; `fail` fails it at
the rule's own severity; `off` makes no finding. A pack without the rule gets no finding, and
under `fail` its report says so among its degradations."""

import heapq
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from hashlib import blake2b

from corelata.assumptions import Problems
from corelata.ingest.units import is_hidden
from corelata.schema import Confidence, ReportBody, Source
from corelata.schema.overlap import (
    OverlapGroup,
    PassageMatch,
    SharedPassages,
    SourceOverlap,
)

MIN_WORDS = 8  # a shorter passage (a heading, a dateline) is not compared
SHINGLE = 4  # words in each hashed run
SKETCH = 64  # hashes a passage keeps: its lowest
POSTINGS = 32  # passages a hash lists, the first found
PAIR_CONTAINMENT = 0.5  # of the shorter passage's runs in the other, for a match
SOURCE_SHARE = 0.3  # of the smaller source's passages matched, for two sources to overlap
MAX_PASSAGES = 20_000  # passages compared in all
EXAMPLES = 20  # passage pairs the output lists

OVERLAP_RULE = "icd206.src.1"
OVERLAP_FIX = (
    "Lower the confidence of each key judgment named, or rest it also on a source outside the "
    "group that supports it independently; say in the source summary which sources repeat each "
    "other's text."
)
OVERLAP_CUT = "source overlap check cut short"
OVERLAP_UNENFORCED = "source overlap check unenforced"

_WORD = re.compile(r"\w+")


def passage_words(text: str) -> list[str]:
    """`text`'s words as the check compares them: NFKC, case-folded."""
    return _WORD.findall(unicodedata.normalize("NFKC", text).casefold())


@dataclass(frozen=True)
class _Passage:
    ref: str
    source: int  # its source's place in the run's order
    size: int  # distinct 4-word runs
    sketch: frozenset[int]
    lowest: tuple[int, ...]  # the sketch, lowest first


def _passage(ref: str, source: int, words: list[str]) -> _Passage:
    hashes = {
        int.from_bytes(
            blake2b(" ".join(words[i : i + SHINGLE]).encode(), digest_size=8).digest(), "big"
        )
        for i in range(len(words) - SHINGLE + 1)
    }
    lowest = tuple(heapq.nsmallest(SKETCH, hashes))
    return _Passage(ref, source, len(hashes), frozenset(lowest), lowest)


def containment(p: _Passage, q: _Passage) -> float:
    """How much of the shorter passage's runs the other holds, 0 to 1."""
    if p.size <= SKETCH and q.size <= SKETCH:  # each sketch is the whole set
        shared: float = len(p.sketch & q.sketch)
    else:
        union = heapq.nsmallest(SKETCH, p.sketch | q.sketch)
        both = sum(1 for h in union if h in p.sketch and h in q.sketch)
        resemblance = both / len(union)
        shared = resemblance * (p.size + q.size) / (1 + resemblance)
    return min(1.0, shared / min(p.size, q.size))


def _may_match(p: _Passage, q: _Passage) -> bool:
    """False only when `containment(p, q)` cannot reach `PAIR_CONTAINMENT`: an estimate counts
    at most the hashes both sketches hold, so with that count it is an upper bound. On text of
    few distinct words most candidates share only a common run or two, and their estimate, the
    check's dearest step, is skipped; the matches found are the same."""
    if p.size <= SKETCH and q.size <= SKETCH:
        return True
    most = len(p.sketch & q.sketch) / SKETCH
    return most * (p.size + q.size) / (1 + most) / min(p.size, q.size) >= PAIR_CONTAINMENT


def _compared(sources: Sequence[Source], max_passages: int) -> tuple[list[_Passage], int | None]:
    """Every passage the check compares, in the run's order, and the per-source cut when the
    sources hold more than `max_passages`."""
    eligible: list[list[tuple[str, list[str]]]] = []
    for source in sources:
        found = []
        for unit in source.units:
            if is_hidden(unit):
                continue
            words = passage_words(unit.text)
            if len(words) >= MIN_WORDS:
                found.append((f"{source.id}/{unit.id}", words))
        eligible.append(found)
    limit = None
    if sum(len(found) for found in eligible) > max_passages:
        limit = max(1, max_passages // len(sources))
        eligible = [found[:limit] for found in eligible]
    passages = [
        _passage(ref, place, words) for place, found in enumerate(eligible) for ref, words in found
    ]
    return passages, limit


def _matches(passages: list[_Passage]) -> list[tuple[int, int, float]]:
    """Each pair of passages of different sources that match, `(earlier, later, containment)`."""
    postings: dict[int, list[int]] = {}
    found: list[tuple[int, int, float]] = []
    for j, p in enumerate(passages):
        candidates: set[int] = set()
        for h in p.lowest:
            posted = postings.setdefault(h, [])
            candidates.update(i for i in posted if passages[i].source != p.source)
            if len(posted) < POSTINGS:
                posted.append(j)
        for i in sorted(candidates):
            if not _may_match(passages[i], p):
                continue
            share = containment(passages[i], p)
            if share >= PAIR_CONTAINMENT:
                found.append((i, j, share))
    return found


def _overlaps(a: int, b: int, compared: list[int]) -> bool:
    """Whether `a` passages of one source and `b` of another, matched, reach `SOURCE_SHARE` of
    the smaller source's passages compared (`compared`: theirs, in the pair's order)."""
    shares = (a / compared[0], b / compared[1])
    if compared[0] == compared[1]:
        return max(shares) >= SOURCE_SHARE
    return shares[0 if compared[0] < compared[1] else 1] >= SOURCE_SHARE


def find_overlap(sources: Sequence[Source], *, max_passages: int = MAX_PASSAGES) -> SourceOverlap:
    """The sources' overlap; the same output for the same sources, always."""
    passages, limit = _compared(sources, max_passages)
    compared = [0] * len(sources)
    for p in passages:
        compared[p.source] += 1
    matches = _matches(passages)
    matched: dict[tuple[int, int], tuple[set[int], set[int]]] = {}
    for i, j, _ in matches:
        mine, theirs = matched.setdefault((passages[i].source, passages[j].source), (set(), set()))
        mine.add(i)
        theirs.add(j)
    parent = list(range(len(sources)))

    def root(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    pairs = []
    for (a, b), (mine, theirs) in sorted(matched.items()):
        joined = _overlaps(len(mine), len(theirs), [compared[a], compared[b]])
        if joined:
            ra, rb = root(a), root(b)
            parent[max(ra, rb)] = min(ra, rb)
        pairs.append(
            SharedPassages(
                a=sources[a].id,
                b=sources[b].id,
                a_passages=len(mine),
                b_passages=len(theirs),
                overlaps=joined,
            )
        )
    members: dict[int, list[str]] = {}
    for place, source in enumerate(sources):
        members.setdefault(root(place), []).append(source.id)
    return SourceOverlap(
        passages=len(passages),
        per_source_limit=limit,
        groups=[OverlapGroup(sources=ids) for _, ids in sorted(members.items()) if len(ids) > 1],
        pairs=pairs,
        examples=[
            PassageMatch(a=passages[i].ref, b=passages[j].ref, containment=round(share, 3))
            for i, j, share in sorted(matches)[:EXAMPLES]
        ],
    )


def _passages(n: int) -> str:
    return f"{n} passage{'' if n == 1 else 's'}"


def edge_text(pair: SharedPassages) -> str:
    """One overlapping pair, as a finding names it."""
    return (
        f"{pair.a} shares {_passages(pair.a_passages)} with {pair.b}, "
        f"and {pair.b} {pair.b_passages} with {pair.a}"
    )


def overlap_problems(overlap: SourceOverlap, draft: ReportBody) -> Problems:
    """The draft's key judgments at high confidence whose claims cite two or more sources, all
    of one overlap group: one problem each, naming the group's pairs and how many passages each
    shares, and the judgments' claims with evidence."""
    found = Problems()
    claims = {c.id: c for c in draft.claims}
    for n, kj in enumerate(draft.key_judgments, start=1):
        if kj.confidence is not Confidence.HIGH:
            continue
        rests_on = [claims[cid] for cid in kj.claim_ids]
        cited = {ref.split("/", 1)[0] for claim in rests_on for ref in claim.evidence}
        group = overlap.group_of(next(iter(sorted(cited)))) if len(cited) > 1 else None
        if group is None or not cited <= set(group.sources):
            continue
        named = ", ".join(s for s in group.sources if s in cited)
        edges = "; ".join(edge_text(p) for p in overlap.edges(group))
        found.problems.append(
            f"key judgment {n} is at high confidence but its claims cite only {named}, sources "
            f"that repeat each other's passages ({edges})"
        )
        found.claim_ids += [c.id for c in rests_on if c.evidence and c.id not in found.claim_ids]
    return found


@dataclass(frozen=True)
class OverlapFinding:
    """The engine's source-overlap problems on a draft, for `OVERLAP_RULE`; `minor` under the
    profile's `overlap_check: warn`, when the rule fails at minor rather than its own
    severity."""

    found: Problems
    minor: bool


def cut_line(overlap: SourceOverlap) -> str | None:
    """The degradation line for a check that compared only each source's first passages."""
    if overlap.per_source_limit is None:
        return None
    return (
        f"{OVERLAP_CUT}: compared only the first {overlap.per_source_limit} passages of each "
        f"source ({MAX_PASSAGES:,} at most in all)"
    )


def unenforced_line(found: Problems) -> str:
    """The degradation line for a profile's `overlap_check: fail` on a pack without the rule."""
    where = [p.split(" is at high confidence", 1)[0] for p in found.problems]
    verb = "rests" if len(where) == 1 else "rest"
    return (
        f"{OVERLAP_UNENFORCED}: the pack has no rule {OVERLAP_RULE} to fail; {', '.join(where)} "
        f"{verb} only on sources that repeat each other's passages"
    )
