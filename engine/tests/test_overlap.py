"""CRL-277: the engine's source overlap check (`corelata.overlap`), with no model call."""

import random
import time
from datetime import UTC, datetime

import pytest

from corelata import overlap
from corelata.overlap import (
    EXAMPLES,
    MIN_WORDS,
    PAIR_CONTAINMENT,
    POSTINGS,
    SOURCE_SHARE,
    _may_match,
    _Passage,
    _passage,
    containment,
    cut_line,
    find_overlap,
    overlap_problems,
    unenforced_line,
)
from corelata.schema import ReportBody
from corelata.schema.overlap import overlap_counts, overlap_of
from corelata.schema.run import StageResult
from corelata.testing.sources import text_source

_SYLLABLES = ["ka", "lo", "mi", "ne", "ru", "sa", "ti", "vo", "ze", "pa", "do", "gu"]


def vocabulary(seed: int, size: int = 4000) -> list[str]:
    rng = random.Random(seed)
    return ["".join(rng.choice(_SYLLABLES) for _ in range(rng.randint(2, 4))) for _ in range(size)]


WORDS = vocabulary(1)


def paragraph(rng: random.Random, n: int = 40) -> str:
    return " ".join(rng.choice(WORDS) for _ in range(n)) + "."


def paragraphs(seed: int, n: int, words: int = 40) -> list[str]:
    rng = random.Random(seed)
    return [paragraph(rng, words) for _ in range(n)]


def edited(text: str, every: int) -> str:
    """`text` with every `every`-th word replaced by a word no source uses."""
    words = text.split()
    return " ".join(f"edit{i}" if i % every == every - 1 else w for i, w in enumerate(words))


def test_near_identical_sources_form_one_group():
    wire = paragraphs(10, 6)
    out = find_overlap(
        [
            text_source("src1", *wire),
            text_source(
                "src2", "A local outlet reprinted the agency's story in full today.", *wire
            ),
            text_source("src3", *paragraphs(11, 6)),
        ]
    )
    assert [g.sources for g in out.groups] == [["src1", "src2"]]
    [pair] = out.pairs
    assert (pair.a, pair.b, pair.a_passages, pair.b_passages, pair.overlaps) == (
        "src1",
        "src2",
        6,
        6,
        True,
    )
    assert out.passages == 19
    assert [(e.a, e.b, e.containment) for e in out.examples[:2]] == [
        ("src1/u1", "src2/u2", 1.0),
        ("src1/u2", "src2/u3", 1.0),
    ]
    assert out.per_source_limit is None and cut_line(out) is None
    assert out.group_of("src3") is None
    assert out.payload() == [
        {
            "sources": ["src1", "src2"],
            "pairs": [{"a": "src1", "b": "src2", "a_passages": 6, "b_passages": 6}],
        }
    ]


def test_distinct_sources_form_no_group():
    out = find_overlap([text_source(f"src{i}", *paragraphs(20 + i, 8)) for i in range(1, 4)])
    assert out.groups == [] and out.pairs == [] and out.examples == [] and out.payload() == []
    assert out.passages == 24


def test_a_lightly_edited_copy_still_matches_and_a_rewrite_does_not():
    """The pinned edit rate: one word in ten changed keeps about 60% of the 4-word runs, above
    `PAIR_CONTAINMENT`; one word in three changed keeps none."""
    wire = paragraphs(30, 5)
    light = find_overlap(
        [text_source("src1", *wire), text_source("src2", *(edited(p, 10) for p in wire))]
    )
    assert [g.sources for g in light.groups] == [["src1", "src2"]]
    assert all(PAIR_CONTAINMENT <= e.containment < 0.7 for e in light.examples)
    heavy = find_overlap(
        [text_source("src1", *wire), text_source("src2", *(edited(p, 3) for p in wire))]
    )
    assert heavy.groups == [] and heavy.pairs == []


def test_a_paragraph_quoted_inside_a_longer_one_matches():
    rng = random.Random(40)
    quoted = paragraph(rng, 30)
    longer = f"{paragraph(rng, 200)} {quoted} {paragraph(rng, 200)}"
    out = find_overlap([text_source("src1", quoted), text_source("src2", longer)])
    assert [g.sources for g in out.groups] == [["src1", "src2"]]


def test_short_and_hidden_passages_are_not_compared():
    short = "Port of Varna, Bulgaria, 2 May 2026."  # seven words
    assert len(short.split()) < MIN_WORDS
    hidden = paragraphs(50, 1)[0]
    one = text_source("src1", short, hidden, *paragraphs(51, 3))
    two = text_source("src2", short, hidden, *paragraphs(52, 3))
    one = one.model_copy(
        update={
            "units": [
                u.model_copy(update={"meta": {"hidden": True}}) if u.id == "u2" else u
                for u in one.units
            ]
        }
    )
    out = find_overlap([one, two])
    assert out.passages == 7  # src1: three; src2: the same paragraph unhidden, and three
    assert out.groups == [] and out.pairs == []


def test_the_smaller_source_decides_and_a_shared_passage_or_two_is_no_overlap():
    shared = paragraphs(60, 3)
    big = text_source("src1", *shared, *paragraphs(61, 20))
    small = text_source("src2", shared[0], *paragraphs(62, 2))  # 1 of 3: a third
    few = text_source("src3", shared[1], *paragraphs(63, 9))  # 1 of 10
    out = find_overlap([big, small, few])
    assert [(p.a, p.b, p.a_passages, p.b_passages, p.overlaps) for p in out.pairs] == [
        ("src1", "src2", 1, 1, True),
        ("src1", "src3", 1, 1, False),
    ]
    assert SOURCE_SHARE == 0.3 and [g.sources for g in out.groups] == [["src1", "src2"]]
    assert [(c.source_id, c.passages) for c in overlap_counts(out, "src1")] == [("src2", 1)]
    assert [(c.source_id, c.passages) for c in overlap_counts(out, "src2")] == [("src1", 1)]
    assert overlap_counts(out, "src3") == [] and overlap_counts(None, "src1") == []


def test_sources_of_one_size_overlap_on_either_share():
    shared = paragraphs(64, 1)[0]
    rng = random.Random(65)
    # src1 repeats one passage of src2 three times: 3 of 4 of src1, 1 of 4 of src2
    one = text_source("src1", shared, shared, shared, paragraph(rng))
    two = text_source("src2", shared, *(paragraph(rng) for _ in range(3)))
    [pair] = find_overlap([one, two]).pairs
    assert (pair.a_passages, pair.b_passages, pair.overlaps) == (3, 1, True)


def test_a_chain_is_one_group_with_its_pairwise_counts():
    ab, bc = paragraphs(70, 4), paragraphs(71, 4)
    out = find_overlap(
        [
            text_source("src1", *ab),
            text_source("src2", *ab, *bc),
            text_source("src3", *bc),
            text_source("src4", *paragraphs(72, 4)),
        ]
    )
    assert [g.sources for g in out.groups] == [["src1", "src2", "src3"]]
    assert [(p.a, p.b, p.a_passages, p.b_passages) for p in out.pairs] == [
        ("src1", "src2", 4, 4),
        ("src2", "src3", 4, 4),
    ]


def test_forty_sources_echoing_one_story_are_one_group():
    """The posting cap keeps each hash's first 32 passages: the eight sources past them still
    meet those and join the group."""
    story = paragraphs(80, 2)
    sources = [text_source(f"src{i}", *story) for i in range(1, 41)]
    out = find_overlap(sources)
    assert POSTINGS == 32
    assert [g.sources for g in out.groups] == [[s.id for s in sources]]
    assert len(out.examples) == EXAMPLES


def test_the_output_is_deterministic():
    wire = paragraphs(90, 4)
    sources = [
        text_source("src1", *wire, *paragraphs(91, 4)),
        text_source("src2", *(edited(p, 10) for p in wire)),
        text_source("src3", *paragraphs(92, 4)),
    ]
    assert find_overlap(sources) == find_overlap(list(sources))
    assert find_overlap(sources).model_dump() == find_overlap(sources).model_dump()


def test_normalised_text_matches():
    text = paragraphs(95, 1)[0]
    loud = text.upper().replace(" ", "  ").replace(".", "!")
    out = find_overlap([text_source("src1", text), text_source("src2", loud)])
    assert out.examples[0].containment == 1.0


def test_containment_is_estimated_for_long_passages():
    rng = random.Random(96)
    body = paragraph(rng, 400)
    out = find_overlap([text_source("src1", body), text_source("src2", body + " " + body)])
    assert out.examples[0].containment == 1.0
    other = find_overlap([text_source("src1", body), text_source("src2", paragraph(rng, 400))])
    assert other.pairs == []


def test_the_estimate_is_skipped_only_where_it_cannot_match():
    """`_may_match` bounds the estimate from above: a pair it skips never reaches
    `PAIR_CONTAINMENT`, and on text of few distinct words it skips most pairs."""
    rng = random.Random(97)
    few = [f"w{i}" for i in range(40)]
    texts = [[rng.choice(few) for _ in range(rng.randint(8, 300))] for _ in range(60)]
    texts += [t[: len(t) // 2] + ["x"] + t[len(t) // 2 :] for t in texts[:20]]  # near copies
    passages = [_passage(f"s{i}/u1", i, words) for i, words in enumerate(texts)]
    skipped = matched = 0
    for p in passages:
        for q in passages:
            if p is q:
                continue
            reaches = containment(p, q) >= PAIR_CONTAINMENT
            matched += reaches
            if not _may_match(p, q):
                skipped += 1
                assert not reaches
    assert matched and skipped > len(passages) ** 2 / 2


def test_above_the_limit_each_source_gives_its_first_share():
    wire = paragraphs(100, 30)
    sources = [text_source("src1", *wire), text_source("src2", *paragraphs(101, 30), *wire)]
    out = find_overlap(sources, max_passages=40)
    assert out.per_source_limit == 20 and out.passages == 40
    assert out.groups == []  # src2's copies come after its first 20 passages
    assert cut_line(out) == (
        "source overlap check cut short: compared only the first 20 passages of each source "
        "(20,000 at most in all)"
    )
    assert find_overlap(sources, max_passages=90).per_source_limit is None


def _corpus(passages: int) -> list:
    """Four sources of distinct paragraphs, a quarter of them shared by two of them."""
    rng = random.Random(passages)
    per = passages // 4
    shared = [paragraph(rng) for _ in range(per // 4)]
    return [
        text_source(f"src{i}", *(shared if i < 3 else []), *(paragraph(rng) for _ in range(per)))
        for i in range(1, 5)
    ]


def _pairwise(passages: list) -> list[tuple[int, int, float]]:
    """What `_matches` returns, found by comparing every passage with every earlier one."""
    return [
        (i, j, share)
        for j, q in enumerate(passages)
        for i, p in enumerate(passages[:j])
        if p.source != q.source and (share := containment(p, q)) >= PAIR_CONTAINMENT
    ]


def _growth(monkeypatch) -> float:
    """How many times the work grows when the passages grow four times. The work is counted, not
    timed (CRL-335), so the answer is the same on every machine and under any load. What counts is
    each read of a passage's fields, as `_matches`, `_may_match` and `containment` make them; work
    on values copied out of the passages first is not seen."""
    reads = 0

    class Counted(_Passage):
        def __getattribute__(self, name):
            nonlocal reads
            reads += 1
            return super().__getattribute__(name)

    monkeypatch.setattr(overlap, "_Passage", Counted)
    counts = []
    for passages in (200, 800):
        sources, reads = _corpus(passages), 0
        assert find_overlap(sources).passages >= passages
        counts.append(reads)
    return counts[1] / counts[0]


def test_the_work_grows_linearly_with_the_passages(monkeypatch):
    """Criterion 6: four times the passages take about four times the work."""
    growth = _growth(monkeypatch)
    assert growth < 8, (
        f"4 times the passages took {growth:.1f} times the work: linear is about 4, pairwise 16"
    )


def test_a_pairwise_comparison_would_not_grow_linearly(monkeypatch):
    """The control for the test above: comparing every pair finds the same overlap for about
    sixteen times the work."""
    sources = _corpus(200)
    found = find_overlap(sources)
    monkeypatch.setattr(overlap, "_matches", _pairwise)
    assert find_overlap(sources) == found
    assert _growth(monkeypatch) > 12


def test_the_largest_set_finishes_in_bounded_time():
    sources = [text_source(f"src{i}", *paragraphs(200 + i, 2600, 30)) for i in range(1, 9)]
    start = time.process_time()
    out = find_overlap(sources)
    assert out.per_source_limit == 2500 and out.passages == 20_000
    assert time.process_time() - start < 60


# --- the finding: key judgments at high confidence resting on one group ---------------------


def _draft(*judgments: tuple[str, list[str]], claims: dict[str, list[str]]) -> ReportBody:
    return ReportBody.model_validate(
        {
            "title": "t",
            "handling_marking": "UNCLASSIFIED",
            "key_judgments": [
                {"text": f"k{i}", "confidence": confidence, "claim_ids": ids}
                for i, (confidence, ids) in enumerate(judgments)
            ],
            "scope_note": "s",
            "sources": [],
            "analysis": [],
            "alternatives": [],
            "gaps_and_indicators": [],
            "claims": [
                {"id": cid, "text": cid, "kind": "fact", "evidence": refs, "likelihood_term": None}
                for cid, refs in claims.items()
            ],
        }
    )


@pytest.fixture
def chained():
    ab, bc = paragraphs(300, 4), paragraphs(301, 4)
    return find_overlap(
        [
            text_source("src1", *ab),
            text_source("src2", *ab, *bc),
            text_source("src3", *bc),
            text_source("src4", *paragraphs(302, 4)),
        ]
    )


CLAIMS = {
    "c1": ["src1/u1"],
    "c2": ["src2/u1", "src2/u2"],
    "c3": ["src3/u1"],
    "c4": ["src4/u1"],
    "c5": [],
}


def test_a_high_confidence_judgment_resting_on_one_group_is_a_problem(chained):
    draft = _draft(("high", ["c1", "c3", "c5"]), claims=CLAIMS)
    found = overlap_problems(chained, draft)
    assert found.problems == [
        "key judgment 1 is at high confidence but its claims cite only src1, src3, sources that "
        "repeat each other's passages (src1 shares 4 passages with src2, and src2 4 with src1; "
        "src2 shares 4 passages with src3, and src3 4 with src2)"
    ]
    assert found.claim_ids == ["c1", "c3"]
    assert unenforced_line(found) == (
        "source overlap check unenforced: the pack has no rule icd206.src.1 to fail; key "
        "judgment 1 rests only on sources that repeat each other's passages"
    )


@pytest.mark.parametrize(
    "judgment",
    [
        ("moderate", ["c1", "c2"]),  # not high
        ("low", ["c1", "c2"]),
        ("high", ["c2"]),  # one source, however many units
        ("high", ["c1", "c4"]),  # an independent source beside the group
        ("high", ["c4", "c5"]),
    ],
)
def test_other_judgments_are_no_problem(chained, judgment):
    found = overlap_problems(chained, _draft(judgment, claims=CLAIMS))
    assert found.problems == [] and found.claim_ids == []


def test_each_judgment_is_named_once(chained):
    draft = _draft(
        ("high", ["c1", "c2"]), ("moderate", ["c4"]), ("high", ["c2", "c3"]), claims=CLAIMS
    )
    found = overlap_problems(chained, draft)
    assert [p.split(" is ")[0] for p in found.problems] == ["key judgment 1", "key judgment 3"]
    assert found.claim_ids == ["c1", "c2", "c3"]
    assert unenforced_line(found).endswith(
        "key judgment 1, key judgment 3 rest only on sources that repeat each other's passages"
    )


def test_overlap_of_reads_the_last_completed_stage(chained):
    at = datetime(2026, 12, 19, tzinfo=UTC)

    def stage(name, ok=True, output=None):
        return StageResult(
            stage=name, iteration=0, ok=ok, output=output, started_at=at, finished_at=at
        )

    assert overlap_of([stage("ingesting")]) is None
    assert overlap_of([stage("overlap", ok=False)]) is None
    stages = [stage("ingesting"), stage("overlap", output=chained.model_dump(mode="json"))]
    assert overlap_of(stages) == chained
