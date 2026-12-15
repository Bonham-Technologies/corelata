"""CRL-213: which passages of each source the delivered report cites, which a model read in full
without the report citing them, and which no model read in full, computed at delivery with no
model call and kept in the `rendering` stage's output."""

import json

from corelata.coverage import source_coverage
from corelata.ingest.units import source_from_html
from corelata.llm.payload import parse_input
from corelata.llm.types import ChatResponse, ContextOverflowError
from corelata.schema import RunState, Source, SourceUnit
from corelata.schema.coverage import COVERAGE, SourceCoverage, coverage_of
from corelata.stages.context import estimate_tokens
from corelata.testing.sources import text_source
from corelata.trace import format_summary, summarize
from tests.test_ranker import _run, ranked_config
from tests.test_trace import HIDDEN_PAGE

TERMS = [  # each shares the statement's key terms, so the gate reads them first
    f"Varna port capacity note {i} matters to shippers." for i in range(7)
]
FILLER = [f"Paragraph {i} on regional rail timetables and freight wagons." for i in range(20)]
BIG = "b" * 1500  # 600 tokens: over the halved digest chunk (500), so never digested


def _unit(uid: str, text: str = "x", **meta) -> SourceUnit:
    return SourceUnit(id=uid, text=text, locator=f"para {uid[1:]}", kind="paragraph", meta=meta)


def _source(sid: str, *units: SourceUnit) -> Source:
    return text_source(sid, "x").model_copy(update={"units": list(units)})


def _payloads(backend, task: str) -> list[dict]:
    out = [parse_input([m.model_dump() for m in r.messages]) for r in backend.requests]
    return [p for p in out if p["task"] == task]


def _refs(payload: dict) -> list[str]:
    return [u["ref"] for u in payload["units"]]


def _coverage(record) -> dict[str, SourceCoverage]:
    found = coverage_of(record.stages)
    assert found is not None
    return {c.source_id: c for c in found}


def _rendering(record) -> dict:
    return next(s for s in record.stages if s.stage == "rendering").output


# --- the partition ---------------------------------------------------------------------------


def test_each_unit_lands_in_one_bucket_hidden_and_uncited_suspect_never_listed():
    source = _source(
        "src1",
        _unit("u1"),  # cited
        _unit("u2", suspect=True),  # cited, though suspect: cited is not an omission
        _unit("u3"),  # read, not cited
        _unit("u4", hidden=True, suspect=True),  # hidden wins
        _unit("u5", suspect=True),  # suspect, not cited: counted, never listed
        _unit("u6"),  # read by no model
    )
    [cov] = source_coverage(
        [source],
        cited={"src1/u1", "src1/u2", "src1/u4"},  # a hidden ref is never a citation
        read={"src1/u1", "src1/u3", "src1/u5"},
        digested=(),
    )
    assert cov.cited == ["src1/u1", "src1/u2"]
    assert [p.ref for p in cov.read] == ["src1/u3"]
    assert [(p.ref, p.why) for p in cov.not_read] == [("src1/u6", "withheld")]
    assert (cov.hidden, cov.suspect_uncited, cov.ordered_by) == (1, 1, "document")
    assert all(p.score is None for p in [*cov.read, *cov.not_read])
    counts = cov.counts()
    assert (counts.passages, counts.cited, counts.read) == (4, 2, 1)
    assert (counts.not_read_summarised, counts.not_read_withheld) == (0, 1)
    dumped = cov.model_dump(mode="json")
    assert "score" not in dumped["read"][0]  # no score without a ranking


def test_a_digested_sources_unread_units_are_known_only_from_its_summary():
    a = _source("src1", _unit("u1"), _unit("u2"))
    b = _source("src2", _unit("u1"), _unit("u2"))
    first, second = source_coverage([a, b], cited=set(), read={"src2/u1"}, digested={"src2"})
    assert [p.why for p in first.not_read] == ["withheld", "withheld"]
    assert [(p.ref, p.why) for p in second.not_read] == [("src2/u2", "summarised")]
    assert [p.ref for p in second.read] == ["src2/u1"]


def test_with_scores_uncited_passages_go_highest_first_document_order_on_ties():
    source = _source("src1", *[_unit(f"u{i}") for i in range(1, 7)])
    scores = {"src1/u1": 0.1, "src1/u2": 0.9, "src1/u3": 0.5, "src1/u4": 0.5, "src1/u6": 0.7}
    [cov] = source_coverage(
        [source],
        cited={"src1/u3"},
        read={"src1/u1", "src1/u2"},
        digested=(),
        scores=scores,
        method="lexical",
    )
    assert [(p.ref, p.score) for p in cov.read] == [("src1/u2", 0.9), ("src1/u1", 0.1)]
    assert [(p.ref, p.score) for p in cov.not_read] == [
        ("src1/u6", 0.7),
        ("src1/u4", 0.5),
        ("src1/u5", None),  # CRL-220: unscored has no score, and goes after the scored ones
    ]
    assert cov.ordered_by == "lexical"
    assert "score" not in cov.model_dump(mode="json")["not_read"][2]


def test_an_unscored_passage_goes_after_one_scored_below_zero():
    """CRL-220: a rerank score can be negative; a passage the ranking did not score is not
    ranked above it as though it scored 0."""
    source = _source("src1", _unit("u1"), _unit("u2"), _unit("u3"))
    scores = {"src1/u2": -0.25, "src1/u3": 0.0}
    [cov] = source_coverage([source], cited=set(), read=set(), digested=(), scores=scores)
    assert [(p.ref, p.score) for p in cov.not_read] == [
        ("src1/u3", 0.0),
        ("src1/u2", -0.25),
        ("src1/u1", None),
    ]


def test_a_source_at_the_unit_limit_stays_a_few_megabytes():
    """`ingest.max_units_per_source` (50,000): every unit unread and scored is the worst case,
    and it is what the passages route reads back for one source."""
    n = 50_000
    source = _source("src1", *[_unit(f"u{i}") for i in range(1, n + 1)])
    scores = {f"src1/u{i}": 1 / i for i in range(1, n + 1)}
    [cov] = source_coverage(
        [source], cited=set(), read=set(), digested={"src1"}, scores=scores, method="ranker"
    )
    size = len(json.dumps(cov.model_dump(mode="json")))
    assert cov.counts().not_read_summarised == n
    assert size < 3_500_000, size


# --- what a run records --------------------------------------------------------------------


async def test_a_run_without_a_ranker_records_what_the_writer_left_out_for_length(
    run, make_config, fake_backend
):
    """(a) The writer's budget withheld every unit from BIG on; the gate's budget stopped at BIG
    too, so no model read them in full."""
    cfg = make_config(
        pipeline={
            "gate_unit_budget_tokens": 500,
            "writer_unit_budget_tokens": 500,
            "digest_chunk_tokens": 500,
        }
    )
    rec = await run(text_source("src1", *TERMS, BIG, *FILLER), cfg=cfg)
    assert rec.state is RunState.COMPLETED
    drafting = next(s for s in rec.stages if s.stage == "drafting")
    assert drafting.output["withheld_units"] == 1 + len(FILLER)
    cov = _coverage(rec)["src1"]
    assert cov.cited == [f"src1/u{i}" for i in range(1, 6)]  # the writer cites five
    assert [p.ref for p in cov.read] == ["src1/u6", "src1/u7"]
    assert [(p.ref, p.why) for p in cov.not_read] == [
        (f"src1/u{i}", "withheld") for i in range(8, 9 + len(FILLER))
    ]
    assert (cov.hidden, cov.suspect_uncited, cov.ordered_by) == (0, 0, "document")
    assert set(_rendering(rec)) == {"status", COVERAGE}


async def test_units_only_a_refused_request_carried_are_not_read(run, make_config, fake_backend):
    """(b) The writer's first request overflows; the budget is halved and the request re-cut.
    A unit only the refused request carried was read by no model."""
    cfg = make_config(
        pipeline={
            "gate_unit_budget_tokens": 500,
            "writer_unit_budget_tokens": 1000,
            "digest_chunk_tokens": 500,
        }
    )
    fake_backend.script("writer", ContextOverflowError("too long"))
    source = text_source("src1", *TERMS, *FILLER, BIG, *FILLER[:5])
    rec = await run(source, cfg=cfg)
    assert rec.state is RunState.COMPLETED and not rec.digests  # BIG keeps src1 whole
    refused, kept = (set(_refs(p)) for p in _payloads(fake_backend, "writer"))
    [gate] = _payloads(fake_backend, "gate")
    only_refused = refused - kept - set(_refs(gate))
    assert only_refused
    cov = _coverage(rec)["src1"]
    not_read = {p.ref: p.why for p in cov.not_read}
    assert {ref: not_read.get(ref) for ref in only_refused} == dict.fromkeys(
        only_refused, "withheld"
    )
    assert kept <= set(cov.cited) | {p.ref for p in cov.read}


async def test_an_overflow_on_the_second_draft_keeps_what_the_first_writer_read(
    run, make_config, fake_backend
):
    """Units the first draft's writer read stay read when the second draft's request overflows
    and is re-cut to a smaller budget."""
    cfg = make_config(
        pipeline={
            "gate_unit_budget_tokens": 500,
            "writer_unit_budget_tokens": 1000,
            "digest_chunk_tokens": 500,
        }
    )
    chat = fake_backend.chat
    writers = 0

    async def second_writer_overflows(request):
        nonlocal writers
        if parse_input([m.model_dump() for m in request.messages])["task"] == "writer":
            writers += 1
            if writers == 2:
                fake_backend.requests.append(request)
                raise ContextOverflowError("too long")
        return await chat(request)

    fake_backend.chat = second_writer_overflows
    source = text_source("src1", *TERMS, *FILLER, "UNSOURCED detail on Varna.", BIG)
    rec = await run(source, cfg=cfg)
    assert rec.state is RunState.COMPLETED and rec.iterations >= 1
    first, refused, third, *_ = (set(_refs(p)) for p in _payloads(fake_backend, "writer"))
    assert first - third  # the halved budget no longer reaches them
    cov = _coverage(rec)["src1"]
    assert first <= set(cov.cited) | {p.ref for p in cov.read}


async def test_an_auditor_overflow_leaves_the_why_of_what_the_delivered_drafts_writer_had(
    run, make_config, fake_backend
):
    """CRL-220: the auditor's first request overflows, so the run halves its budgets and
    digests src1, which the writer of the delivered draft read without a digest. Its passages
    that writer's budget left out stay `withheld`: that writer never had src1's summary."""
    cfg = make_config(
        pipeline={
            "digest_threshold_tokens": 1000,
            "digest_chunk_tokens": 500,
            "writer_unit_budget_tokens": 1000,
            "gate_unit_budget_tokens": 500,
        }
    )
    fake_backend.script("auditor", ContextOverflowError("too long"))
    rail = [f"Rail note {i} on regional timetables and freight wagons." for i in range(35)]
    a = text_source("src1", *TERMS[:2], *rail)  # under the threshold until it is halved
    # over the threshold from the start; the gate cites its digest's sections, whose units
    # spend the writer's budget before src1's rail notes
    b = text_source("src2", *[f"Varna port capacity brief {i}: {'w' * 950}" for i in range(3)])
    rec = await run(a, b, cfg=cfg)
    assert rec.state is RunState.COMPLETED and rec.iterations == 0
    assert [d.source_id for d in rec.digests] == ["src1", "src2"]  # src1 since the overflow
    assert not [p for p in _payloads(fake_backend, "writer") if "src1" in str(p["digests"])]
    drafting = next(s for s in rec.stages if s.stage == "drafting")
    assert drafting.output["withheld_units"]
    cov = _coverage(rec)["src1"]
    assert cov.not_read and {p.why for p in cov.not_read} == {"withheld"}
    assert {p.why for p in _coverage(rec)["src2"].not_read} <= {"summarised"}


async def test_the_gate_reads_a_forced_digest_source_and_the_rest_is_known_from_its_summary(
    run, make_config, fake_backend
):
    """(c) src2 is digested only so src1 fits the writer's budget; the gate still reads its best
    units in full (no ranker), and the rest the writer knew only from its summary."""
    cfg = make_config(
        pipeline={
            "digest_threshold_tokens": 2000,
            "writer_unit_budget_tokens": 500,
            "gate_unit_budget_tokens": 500,
        }
    )
    a = text_source("src1", *[f"Rail note {i} on freight wagons." for i in range(20)])
    b = text_source(
        "src2",
        *[f"Brief {i}: Varna port capacity expansion matters to shippers." for i in range(30)],
    )
    rec = await run(a, b, cfg=cfg)
    assert rec.state is RunState.COMPLETED
    assert [d.source_id for d in rec.digests] == ["src2"]
    [gate] = _payloads(fake_backend, "gate")
    gate_src2 = {r for r in _refs(gate) if r.startswith("src2/")}
    cov = _coverage(rec)["src2"]
    assert gate_src2 and gate_src2 == set(cov.cited) | {p.ref for p in cov.read}
    assert cov.not_read and {p.why for p in cov.not_read} == {"summarised"}
    assert len(gate_src2) + len(cov.not_read) == 30
    src1 = _coverage(rec)["src1"]
    assert {p.ref for p in src1.read} | set(src1.cited) == set(a.refs())  # the writer read it


async def test_a_unit_cited_only_by_an_earlier_draft_ends_read(run, fake_backend):
    """(d) The second draft cites c2's passage no more: it was read, and is not cited."""
    chat = fake_backend.chat

    async def second_draft_drops_c2(request):
        response = await chat(request)
        payload = parse_input([m.model_dump() for m in request.messages])
        if payload["task"] != "writer" or payload["iteration"] != 1:
            return response
        body = json.loads(response.content)
        claims = {c["id"]: c for c in body["claims"]}
        claims["c2"]["evidence"] = list(claims["c1"]["evidence"])
        return ChatResponse(content=json.dumps(body), tokens_in=10, tokens_out=10)

    fake_backend.chat = second_draft_drops_c2
    rec = await run(text_source("src1", *TERMS[:3], "UNSOURCED detail on Varna."))
    assert rec.iterations == 1
    first = rec.drafts[0].report.claims
    dropped = next(c for c in first if c.id == "c2").evidence[0]
    cov = _coverage(rec)["src1"]
    assert dropped not in cov.cited and dropped in {p.ref for p in cov.read}


async def test_hidden_and_suspect_passages_are_counted_never_listed(run):
    rec = await run(source_from_html("src1", HIDDEN_PAGE, name="port.html"))
    cov = _coverage(rec)["src1"]
    listed = set(cov.cited) | {p.ref for p in [*cov.read, *cov.not_read]}
    assert cov.hidden == 2 and {"src1/u3", "src1/u4"}.isdisjoint(listed)
    assert "src1/u5" not in {p.ref for p in [*cov.read, *cov.not_read]}
    assert cov.hidden + cov.suspect_uncited + cov.counts().passages == 5


async def test_a_degraded_delivery_still_records_coverage(run, fake_backend):
    """(e) The auditor never answers; the run has no verifier: coverage is still recorded."""
    fake_backend.script("auditor", *["this is not JSON"] * 4)
    rec = await run()
    assert rec.state is RunState.COMPLETED and rec.report.metadata.degradations
    assert "verifying" not in {s.stage for s in rec.stages}
    assert _coverage(rec)["src1"].cited


async def test_a_gate_rejected_run_records_no_coverage(run):
    rec = await run(statement="Lunar helium mining")
    assert rec.state is RunState.GATE_REJECTED
    assert coverage_of(rec.stages) is None and summarize(rec).coverage is None
    assert "coverage" not in summarize(rec).model_dump()
    assert "passages cited" not in format_summary(summarize(rec))


# --- with a ranker --------------------------------------------------------------------------


async def test_with_a_ranker_uncited_passages_are_ordered_by_its_score():
    record, _ = await _run(ranked_config(ranking={"writer_budget_tokens": 60}))
    cov = _coverage(record)
    for c in cov.values():
        assert c.ordered_by == "ranker"
        for listed in (c.read, c.not_read):
            scores = [p.score for p in listed]
            assert None not in scores and scores == sorted(scores, reverse=True)
    assert cov["src2"].not_read and {p.why for p in cov["src2"].not_read} == {"summarised"}


async def test_on_the_lexical_fallback_they_are_ordered_by_its_scores():
    from corelata.llm.types import PermanentBackendError
    from corelata.testing.fake_backend import FakeBackend

    backend = FakeBackend()
    backend.script("rerank", *[PermanentBackendError("fake: HTTP 404")] * 6)
    record, _ = await _run(ranked_config(), backend=backend)
    for c in _coverage(record).values():
        assert c.ordered_by == "lexical"
        scores = [p.score for p in c.not_read]
        assert scores == sorted(scores, reverse=True)


# --- the trace summary ----------------------------------------------------------------------


async def test_the_summary_and_corelata_trace_give_the_counts(run, make_config):
    cfg = make_config(
        pipeline={
            "gate_unit_budget_tokens": 500,
            "writer_unit_budget_tokens": 500,
            "digest_chunk_tokens": 500,
        }
    )
    rec = await run(text_source("src1", *TERMS, BIG, *FILLER), cfg=cfg)
    s = summarize(rec)
    assert [c.model_dump() for c in s.coverage] == [
        {
            "source_id": "src1",
            "passages": 28,
            "cited": 5,
            "read": 2,
            "not_read_summarised": 0,
            "not_read_withheld": 21,
            "hidden": 0,
            "suspect_uncited": 0,
            "ordered_by": "document",
        }
    ]
    text = format_summary(s)
    assert (
        "coverage (passages the report cites, and those read in full or not):\n"
        "  src1: 5 of 28 passages cited; 2 read in full, not cited; 21 not read in full "
        "(21 left out for length)\n"
    ) in text


async def test_the_summary_line_names_summaries_hidden_and_suspect_passages(run, make_config):
    rec = await run(source_from_html("src1", HIDDEN_PAGE, name="port.html"))
    assert "; 2 hidden; 1 read as instructions to an AI, not cited" in format_summary(
        summarize(rec)
    )
    long = text_source("src2", *[f"Paragraph {i} on Varna port." for i in range(60)])
    cfg = make_config(pipeline={"digest_threshold_tokens": 500})
    rec = await run(text_source("src1", *TERMS), long, cfg=cfg)
    assert rec.digests
    assert "known only from its source's summary" in format_summary(summarize(rec))


def test_an_estimate_is_what_the_budgets_count():
    # the tests above size their budgets with this: BIG is 600 tokens, each TERMS line ~20
    assert estimate_tokens(BIG, 2.5) == 600
    assert all(estimate_tokens(t, 2.5) <= 25 for t in TERMS)
