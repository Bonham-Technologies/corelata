"""CRL-171: the optional ranker role orders the run's own units by the customer's embeddings or
rerank server; unset, every request and the trace are those of the release before."""

import asyncio
import hashlib
import json
import math
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import yaml
from pydantic import ValidationError

from corelata.config import CorelataConfig, config_hash, validate_config
from corelata.doctor import RANKER_PROBE_DOCUMENTS, run_doctor
from corelata.llm.agent import CallLog
from corelata.llm.openai_compat import OpenAICompatBackend
from corelata.llm.payload import parse_input
from corelata.llm.registry import build_backends
from corelata.llm.types import PermanentBackendError, ScoreRequest, TransientBackendError
from corelata.pipeline import (
    DEGRADATION_CHARS,
    RANKER_FALLBACK,
    NullObserver,
    RunOptions,
    discover,
    run_report,
)
from corelata.prompts.library import PromptLibrary
from corelata.schema import CheckStatus, ReportStatus, RunRecord, RunState
from corelata.schema.ranking import (
    FIRST_LINE_MAX,
    RankedUnit,
    first_line,
    ranking_of,
    with_first_lines,
)
from corelata.stages.context import StageContext, estimate_tokens
from corelata.stages.rank import (
    MIN_DOCUMENT_BYTES,
    clip,
    cosine,
    document_bytes,
    lexical_scores,
    rank_units,
)
from corelata.testing.fake_backend import FakeBackend
from corelata.testing.fake_openai import FakeOpenAIServer
from corelata.testing.sources import text_source
from corelata.testing.synthetic import (
    EMBEDDING_DIMENSIONS,
    synthetic_embedding,
    synthetic_embeddings,
    synthetic_rerank,
)
from corelata.trace import format_summary, summarize
from tests.conftest import build_config

STATEMENT = "Varna port capacity expansion matters to shippers"
# A long source the run digests, with the passage that matters worded apart from the statement,
# beside a short source the gate and the writer read in full.
LONG = [f"Paragraph {i} on regional rail timetables and freight wagons." for i in range(40)]
LONG[23] = "The harbour at Varna enlarged its container terminals, which shippers welcomed."
SHORT = [
    "The port of Varna expanded its container capacity in 2025.",
    "Capacity expansion was financed by a state bank.",
]
PIPELINE = {"digest_threshold_tokens": 500, "gate_unit_budget_tokens": 500}

# What a run sent and recorded before the ranker existed, captured on main at d216045 without the
# CRL-171 code: its config_hash, the sha256 of every request and the sha256 of its trace
# (`corelata_version` set aside), with evidence quotes off and required. Re-pinned from main at
# bd08069, whose requests were the same and whose trace differed only in the writer (8 -> 9) and
# conveyor (4 -> 5) prompt versions that CRL-149 bumped. Re-pinned for CRL-206, whose writer
# (9 -> 10) and auditor (6 -> 7) versions change those two roles' requests (the writer's prompt
# text, the auditor's payload order) and the trace's prompt versions; config_hash and every other
# request are unchanged. Re-pinned for CRL-247, whose conveyor version (5 -> 6) changes the
# conveyor's requests (its prompt text and payload order) and the trace's prompt versions, and
# nothing else. Re-pinned for CRL-232, whose writer version (10 -> 11) adds one bullet to the
# writer's prompt and a required `derived` boolean to its schema's claim, and whose synthetic
# writer answers it, so every claim in a payload, a reply and the trace carries `"derived": false`
# and the trace's writer prompt version is 11; config_hash and nothing else changes. Re-pinned
# for CRL-277: every request is unchanged (the gate 3, writer 12 and auditor 8 prompts read as
# before when no sources overlap), and the trace differs only in those three prompt versions and
# the `overlap` stage of a run with two sources; with both set aside it hashes to the pin before.
# Re-pinned for CRL-310, whose writer and conveyor schemas make a claim's `likelihood_term` null or
# one of the lexicon's terms; config_hash, the trace and the rest of every request are unchanged.
PINNED = {
    "off": (
        "ae2aeddabb9d6d24",
        "3130d10cd638b2aa4ef5ff8cdbe4e2339b3f8400119f17bf29d049c128a07c0e",
        "00786d3ad76fa17745f3098c8bac154c67f54324b7d0b8cf3c56923b30954189",
    ),
    "required": (
        "2bbc4479e681a7c5",
        "8013f7a71aecff64067a72f1251b7a978783a638eb0b4fceb2e5e913772734e4",
        "45a1f8af64dda8a02cac11d5f5162469341a77919921b1ccf6fe3f62ca3bccac",
    ),
}


async def _run(cfg, *sources, backend=None, statement=STATEMENT) -> tuple[RunRecord, FakeBackend]:
    backend = backend or FakeBackend()
    record = await run_report(
        cfg,
        list(sources) or [text_source("src1", *SHORT), text_source("src2", *LONG)],
        RunOptions(value_statement=statement, run_id="pin"),
        backends={"fake": backend},
        prompts=PromptLibrary(),
        log=CallLog(),
        now=lambda: datetime(2026, 10, 12, tzinfo=UTC),
    )
    return record, backend


def _task(request) -> str:
    return parse_input([m.model_dump() for m in request.messages])["task"]


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _fingerprint(cfg, record: RunRecord, backend: FakeBackend) -> tuple[str, str, str]:
    requests = json.dumps([r.model_dump(mode="json") for r in backend.requests], sort_keys=True)
    # CRL-213 added the `rendering` stage output's `coverage` key to every report run; set it
    # aside, as `corelata_version` is, so the pin still proves that nothing else changed
    stages = [
        s.model_copy(update={"output": {k: v for k, v in s.output.items() if k != "coverage"}})
        if s.stage == "rendering" and s.output
        else s
        for s in record.stages
    ]
    # CRL-239 made the fake count prompts realistically; put back the flat 10 tokens a call it
    # counted when the pin was taken, so the pin still proves that nothing else changed
    calls = [c.model_copy(update={"tokens_in": 10}) for c in record.llm_calls]
    by_role = {
        role: {**d, "tokens_in": 10 * d["calls"]} for role, d in record.usage.by_role.items()
    }
    usage = record.usage.model_copy(update={"tokens_in": 10 * len(calls), "by_role": by_role})
    flat = {"corelata_version": "-", "stages": stages, "llm_calls": calls, "usage": usage}
    trace = record.model_copy(update=flat).model_dump_json()
    return config_hash(cfg), _digest(requests), _digest(trace)


@pytest.mark.parametrize("quotes", ["off", "required"])
async def test_unset_requests_and_trace_are_byte_for_byte_those_before(quotes):
    """Acceptance 1: without `roles.ranker` nothing the run sends or records changes."""
    cfg = build_config(pipeline={**PIPELINE, "evidence_quotes": quotes})
    record, backend = await _run(cfg)
    assert [d.source_id for d in record.digests] == ["src2"]
    assert _fingerprint(cfg, record, backend) == PINNED[quotes]


RANKER_MODELS = {
    **build_config().model_dump()["models"],
    "rerank-m": {"backend": "fake", "kind": "rerank", "context_window": 8192},
    "embed-m": {"backend": "fake", "kind": "embeddings", "context_window": 8192},
}


def ranked_config(model: str = "rerank-m", **pipeline) -> CorelataConfig:
    base = build_config()
    return build_config(
        models=RANKER_MODELS,
        roles={**base.roles.model_dump(), "ranker": {"model": model}},
        pipeline={**PIPELINE, **pipeline},
    )


def _payloads(backend: FakeBackend, task: str) -> list[dict]:
    out = [parse_input([m.model_dump() for m in r.messages]) for r in backend.requests]
    return [p for p in out if p["task"] == task]


# A source the gate reads in full (no digest), whose passage that matters shares no key term with
# the statement but its stems: "expanded" for "expansion", "shipping" for "shippers".
PARAPHRASE = "The harbour expanded its terminals, a boon for shipping lines."
FILLER = [f"Paragraph {i} on regional rail timetables and freight wagons." for i in range(40)]
FILLER[30] = PARAPHRASE


@pytest.mark.parametrize("model", ["rerank-m", "embed-m"])
async def test_the_gate_reads_units_in_ranker_order_with_the_same_budget_cut(model):
    """Acceptance 2: with a ranker the gate's units are ordered by its score, ties by document
    order, and cut at the same budget; without it the paraphrase is past the cut."""
    source = text_source("src1", *FILLER)
    full = {**PIPELINE, "digest_threshold_tokens": 6000}  # the gate reads src1 in full
    plain, before = await _run(build_config(pipeline=full), source)
    ranked, after = await _run(ranked_config(model, **full), source)
    first = [u["ref"] for u in _payloads(before, "gate")[0]["units"]]
    chosen = [u["ref"] for u in _payloads(after, "gate")[0]["units"]]
    assert "src1/u31" not in first and first == [f"src1/u{i}" for i in range(1, len(first) + 1)]
    assert chosen[0] == "src1/u31" and len(chosen) == len(first)
    # every other unit scores alike, so document order breaks the tie
    assert chosen[1:] == [r for r in first if r != "src1/u31"][: len(chosen) - 1]
    gating = next(s for s in ranked.stages if s.stage == "gating")
    units = gating.output["ranked_units"]
    assert [u["ref"] for u in units] == chosen and [u["rank"] for u in units][:2] == [1, 2]
    assert units[0]["score"] > units[1]["score"]
    assert "ranked_units" not in next(s for s in plain.stages if s.stage == "gating").output
    endpoint = "rerank" if model == "rerank-m" else "embeddings"
    assert {e for e, _ in after.score_requests} == {endpoint}
    assert after.score_requests[0][1].query == STATEMENT


async def test_set_the_chat_requests_differ_only_in_the_units_chosen():
    """The ranker's calls go to its own endpoint; the gate and the writer get the same keys."""
    _, before = await _run(build_config(pipeline=PIPELINE))
    _, after = await _run(ranked_config())
    assert [_task(r) for r in after.requests] == [_task(r) for r in before.requests]
    for b, a in zip(_payloads(before, "gate"), _payloads(after, "gate"), strict=True):
        assert set(a) == set(b)
    assert config_hash(ranked_config()) != config_hash(build_config(pipeline=PIPELINE))


@pytest.mark.parametrize("quotes", ["off", "required"])
async def test_the_writer_reads_the_best_units_of_a_digested_source_in_full(quotes):
    """Acceptance 3: beside src2's digest the writer reads its top-scored units in full, in
    document order, up to `pipeline.ranking.writer_budget_tokens`; with quotes required it
    quotes them like any unit it read in full."""
    cfg = ranked_config(evidence_quotes=quotes, ranking={"writer_budget_tokens": 60})
    record, backend = await _run(cfg)
    assert record.state is RunState.COMPLETED and record.status is ReportStatus.CLEAN
    writer = _payloads(backend, "writer")[0]
    refs = [u["ref"] for u in writer["units"]]
    assert refs[:2] == ["src1/u1", "src1/u2"]
    added = refs[2:]
    assert "src2/u24" in added and all(r.startswith("src2/") for r in added)
    assert added == sorted(added, key=lambda r: int(r.split("/u")[1]))
    text = {u["ref"]: u["text"] for u in writer["units"]}
    assert text["src2/u24"] == LONG[23]
    drafting = next(s for s in record.stages if s.stage == "drafting")
    ranked = drafting.output["ranked_units"]
    assert ranked[0]["ref"] == "src2/u24" and ranked[0]["rank"] == 1
    assert sorted(u["ref"] for u in ranked) == sorted(added)
    assert len(added) * estimate_tokens(LONG[0], 2.5) <= 60 + estimate_tokens(LONG[23], 2.5)
    check = _context(cfg, record).quote_check()
    if quotes == "off":
        assert check is None
    else:
        assert check is not None and check.needs_quote("src2/u24") and check.needs_quote("src1/u1")
        assert not check.needs_quote("src2/u40")


def _context(cfg, record: RunRecord) -> StageContext:
    """A stage context with the run's digests and the writer's last ranked units."""
    from corelata.ingest.units import UnitIndex
    from corelata.standards.loader import load_pack

    ctx = StageContext(
        cfg=cfg,
        runner=None,  # type: ignore[arg-type]
        pack=load_pack("icd203-base"),
        sources=record.sources,
        index=UnitIndex.from_sources(record.sources),
        value_statement=record.value_statement,
        digests={d.source_id: d for d in record.digests},
    )
    drafting = [s for s in record.stages if s.stage == "drafting"][-1]
    ctx.writer_ranked = [RankedUnit(**u) for u in drafting.output["ranked_units"]]
    return ctx


async def test_a_zero_writer_budget_adds_no_unit():
    record, backend = await _run(ranked_config(ranking={"writer_budget_tokens": 0}))
    refs = [u["ref"] for u in _payloads(backend, "writer")[0]["units"]]
    assert refs == ["src1/u1", "src1/u2"]
    drafting = next(s for s in record.stages if s.stage == "drafting")
    assert drafting.output["ranked_units"] == []


async def test_the_trace_records_the_ranker_and_each_chosen_unit():
    """Acceptance 4: a `ranking` stage after ingesting with the model, and the summary's
    `ranking` with the gate's and the writer's units, each with its score and rank."""
    record, _ = await _run(ranked_config())
    stages = [s.stage for s in record.stages]
    assert stages[:4] == ["ingesting", "ranking", "overlap", "gating"]  # CRL-277: two sources
    ranking = record.stages[1]
    assert ranking.ok and ranking.error is None
    assert ranking.output == {
        "model": "rerank-m",
        "kind": "rerank",
        "method": "ranker",
        "units": len(SHORT) + len(LONG),
    }
    summary = summarize(record).ranking
    assert summary is not None and summary.model == "rerank-m"
    assert summary.gate_units and summary.writer_units[0].ref == "src2/u24"
    # CRL-233: each with its passage's first line; the stage outputs carry none
    assert summary.writer_units[0].first_line == LONG[23]
    assert all(u.first_line for u in summary.gate_units)
    gating = next(s for s in record.stages if s.stage == "gating")
    assert all(set(u) == {"ref", "score", "rank"} for u in gating.output["ranked_units"])
    assert "ranking" not in summarize((await _run(build_config(pipeline=PIPELINE)))[0]).model_dump()
    text = format_summary(summarize(record))
    assert "passages chosen by rerank-m (rerank, 42 units scored):" in text
    assert "  writer: #1 src2/u24 (" in text
    assert record.report is not None and record.report.metadata.degradations == []


def test_a_ranked_units_first_line_is_its_first_text_cut_short():
    """CRL-233: the first non-blank line, its whitespace collapsed, cut with an ellipsis."""
    assert first_line("\n  \n  Varna   port\tcapacity \nsecond line") == "Varna port capacity"
    assert first_line("   \n") == ""
    long = first_line("word " * 100)
    assert len(long) == FIRST_LINE_MAX and long.endswith("word…")
    assert first_line("x" * FIRST_LINE_MAX) == "x" * FIRST_LINE_MAX


async def test_first_lines_leave_a_unit_whose_text_is_missing_or_blank_alone():
    record, _ = await _run(ranked_config())
    ranking = ranking_of(record.stages)
    assert ranking is not None and with_first_lines(None, {}) is None
    ref = ranking.gate_units[0].ref
    lined = with_first_lines(ranking, {ref: "  \n"})
    assert lined is not None and all(u.first_line is None for u in lined.gate_units)
    assert "first_line" not in lined.model_dump()["gate_units"][0]


@pytest.mark.parametrize(
    "fault",
    [
        PermanentBackendError("fake: HTTP 404: no route /v1/rerank"),
        TransientBackendError("fake: timeout calling rerank"),
    ],
)
async def test_a_ranker_failure_falls_back_to_lexical_weighting_and_delivers(fault):
    """Acceptance 5: a ranker that fails (a timeout after every retry) leaves the run on the
    BM25-style weighting; the ranking row records the error and the report the degradation."""
    backend = FakeBackend()
    backend.script("rerank", *([fault] * 6))  # 2 batches, 3 attempts each at most
    record, _ = await _run(ranked_config(), backend=backend)
    assert record.state is RunState.COMPLETED
    ranking = record.stages[1]
    assert ranking.stage == "ranking" and not ranking.ok and ranking.error == str(fault)
    assert ranking.output["method"] == "lexical" and ranking.output["error"] == str(fault)
    assert record.report is not None and record.status is ReportStatus.FINDINGS_OPEN
    assert record.report.metadata.degradations == [f"{RANKER_FALLBACK}: {fault}"]
    summary = summarize(record).ranking
    assert summary is not None and summary.method == "lexical"
    # lexical weighting: no zero-score unit of a digested source is added for the writer
    assert all(u.score > 0 for u in summary.writer_units)
    assert "passages chosen by lexical weighting (ranker rerank-m failed:" in format_summary(
        summarize(record)
    )


async def test_a_transient_ranker_error_is_retried():
    backend = FakeBackend()
    backend.script("rerank", TransientBackendError("fake: HTTP 503"))
    record, _ = await _run(ranked_config(), backend=backend)
    assert record.stages[1].ok and record.stages[1].output["method"] == "ranker"
    assert len(backend.score_requests) == 3  # 2 batches, one of them sent again


async def test_a_failed_batch_stops_the_others_at_once():
    """Any failed batch decides the fallback, so the batches still waiting on a slow or dead
    server are cancelled rather than each spending the retry policy's timeouts first."""
    started: list[int] = []
    cancelled: list[int] = []

    class Stuck(FakeBackend):
        async def rerank(self, request):
            started.append(len(started))
            if len(started) == 1:
                raise PermanentBackendError("fake: HTTP 500")
            try:
                await asyncio.Event().wait()  # a server that never answers
            except asyncio.CancelledError:
                cancelled.append(len(started))
                raise
            return []  # pragma: no cover - never reached

    record, _ = await asyncio.wait_for(
        _run(ranked_config(ranking={"batch_units": 10}), backend=Stuck()), 10
    )
    assert record.stages[1].error == "fake: HTTP 500"
    assert record.state is RunState.COMPLETED
    assert len(started) == 5 and len(cancelled) == 4


async def test_a_fallback_leaves_no_cancel_request_on_the_run():
    """The run's own task carries no cancel request after a fallback, so a timeout the run
    enters later still ends in TimeoutError, and Ctrl-C still reaches the CLI as such (on
    Python 3.12 a task group over the batches left one behind)."""
    backend = FakeBackend()
    backend.script("rerank", PermanentBackendError("fake: HTTP 500"))
    record, _ = await _run(ranked_config(ranking={"batch_units": 10}), backend=backend)
    assert record.stages[1].error == "fake: HTTP 500"
    assert asyncio.current_task().cancelling() == 0
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.01):
            await asyncio.Event().wait()


@pytest.mark.parametrize("cancel_first", [True, False])
async def test_a_cancel_beside_a_failed_batch_stops_the_run(cancel_first):
    """A cancel (a stopped worker, Ctrl-C) landing in the same loop tick as a batch failure
    cancels the run: no fallback, nothing after ranking runs, no batch left running."""
    loop = asyncio.get_running_loop()
    run: list[asyncio.Task] = []
    left: list[int] = []
    asked: list[int] = []  # the chat requests made by the time the batch failed

    class FailBesideCancel(FakeBackend):
        async def rerank(self, request):
            self.score_requests.append(("rerank", request))
            if len(self.score_requests) > 1:
                try:
                    await asyncio.Event().wait()  # a server that never answers
                finally:
                    left.append(1)
            asked.append(len(self.requests))
            if cancel_first:
                run[0].cancel()
            else:
                loop.call_soon(run[0].cancel)  # after the batch's failure is seen
            raise PermanentBackendError("fake: HTTP 500")

    backend = FailBesideCancel()
    run.append(
        asyncio.create_task(_run(ranked_config(ranking={"batch_units": 10}), backend=backend))
    )
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(run[0], 10)
    assert run[0].cancelled()
    assert len(backend.score_requests) == 5 and len(left) == 4
    assert len(backend.requests) == asked[0]  # neither the gate nor the writer was asked


async def test_a_second_cancel_while_the_batches_wind_down_still_waits_for_them():
    """A run cancelled again while its batches are still ending waits for every one of them,
    then ends cancelled: no scoring request outlives the run."""
    release = asyncio.Event()
    started: list[int] = []
    ended: list[int] = []

    class SlowToStop(FakeBackend):
        async def rerank(self, request):
            started.append(1)
            try:
                await asyncio.Event().wait()  # a server that never answers
            except asyncio.CancelledError:
                await release.wait()  # a request that takes a while to wind down
                raise
            finally:
                ended.append(1)
            return []  # pragma: no cover - never reached

    run = asyncio.create_task(
        _run(ranked_config(ranking={"batch_units": 10}), backend=SlowToStop())
    )
    for _ in range(1000):
        if len(started) == 5:
            break
        await asyncio.sleep(0)
    assert len(started) == 5
    run.cancel()
    for _ in range(5):
        await asyncio.sleep(0)
    run.cancel()
    for _ in range(5):
        await asyncio.sleep(0)
    assert not run.done() and ended == []
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(run, 10)
    assert len(ended) == 5


async def test_no_units_need_no_scoring_request():
    backend = FakeBackend()
    ranking = await rank_units(ranked_config(), {"fake": backend}, STATEMENT, [])
    assert (ranking.method, ranking.scores, ranking.error) == ("ranker", {}, None)
    assert backend.score_requests == []


async def test_a_long_degradation_line_is_cut():
    backend = FakeBackend()
    backend.script("rerank", PermanentBackendError("x" * 400))
    record, _ = await _run(ranked_config(), backend=backend)
    assert record.report is not None
    (line,) = record.report.metadata.degradations
    assert len(line) == DEGRADATION_CHARS and line.endswith("…")


async def test_a_backend_kind_that_cannot_score_falls_back():
    class ChatOnly:
        name = "fake"

        def __init__(self) -> None:
            self.inner = FakeBackend()

        async def chat(self, request):
            return await self.inner.chat(request)

        async def list_models(self):
            return ["fake-model"]

        async def aclose(self):
            return None

    record, _ = await _run(ranked_config(), backend=ChatOnly())  # type: ignore[arg-type]
    assert record.stages[1].error == "fake: this backend kind cannot serve rerank"


async def test_a_wrong_count_of_scores_falls_back():
    class Short(FakeBackend):
        async def rerank(self, request):
            return [1.0]

    record, _ = await _run(ranked_config(), backend=Short())
    assert record.stages[1].error == "fake: rerank returned 1 scores for 32 documents"


async def test_a_score_that_is_not_finite_falls_back():
    class Nan(FakeBackend):
        async def rerank(self, request):
            return [math.nan] * len(request.documents)

    record, _ = await _run(ranked_config(), backend=Nan())
    assert record.stages[1].error == "fake: rerank returned a score that is not finite"


async def test_embeddings_of_different_lengths_fall_back():
    class Ragged(FakeBackend):
        async def embeddings(self, request):
            return [[1.0, 0.0], *([[1.0]] * len(request.documents))]

    record, _ = await _run(ranked_config("embed-m"), backend=Ragged())
    assert record.stages[1].error == "embeddings of different lengths"


async def test_units_are_scored_in_batches_and_clipped_to_the_window():
    record, backend = await _run(ranked_config(ranking={"batch_units": 10}))
    assert [len(r.documents) for _, r in backend.score_requests] == [10, 10, 10, 10, 2]
    cfg = ranked_config(digest_threshold_tokens=20000)
    long_unit = "word " * 6000
    record, backend = await _run(cfg, text_source("src1", *SHORT, long_unit))
    sent = backend.score_requests[0][1].documents
    assert sent[:2] == SHORT and sent[2] == long_unit[: len(sent[2])]
    assert len(sent[2].encode()) == document_bytes(cfg.models["rerank-m"], STATEMENT) < 30000


def test_clip_never_cuts_inside_a_character():
    assert clip("abc", 10) == "abc"
    assert clip("aé", 2) == "a"
    assert (
        document_bytes(
            build_config().models["model-a"].model_copy(update={"context_window": 2048}),
            "x" * 20000,
        )
        == MIN_DOCUMENT_BYTES
    )


def test_lexical_scores_weigh_rare_terms_and_saturate():
    texts = {
        "s/u1": "Varna port capacity rose.",
        "s/u2": "Shippers praised the port. The port, the port, the port.",
        "s/u3": "Nothing relevant here at all.",
    }
    scores = lexical_scores("Varna port capacity matters to shippers", texts)
    assert scores["s/u3"] == 0.0
    assert scores["s/u1"] > scores["s/u2"] > 0
    assert lexical_scores("", texts) == {r: 0.0 for r in texts}
    assert lexical_scores("anything", {}) == {}


def test_cosine_of_a_zero_vector_is_zero():
    assert cosine([0.0, 0.0], [1.0, 0.0]) == 0.0


async def test_the_budget_check_counts_the_ranked_units():
    cfg = ranked_config(writer_unit_budget_tokens=20000, ranking={"writer_budget_tokens": 20000})
    record, _ = await _run(cfg)
    assert record.state is RunState.FAILED
    assert "pipeline.ranking.writer_budget_tokens (20000) must be at most 30768" in (
        record.error or ""
    )


async def test_the_budget_check_with_earlier_reports_counts_the_ranked_units():
    cfg = ranked_config(
        writer_unit_budget_tokens=20000,
        ranking={"writer_budget_tokens": 8000},
        prior_judgments={"max_reports": 3, "budget_tokens": 4000},
    )
    record = await run_report(
        cfg,
        [text_source("src1", *SHORT)],
        RunOptions(value_statement=STATEMENT, run_id="pin", prior_reports=[]),
        backends={"fake": FakeBackend()},
        prompts=PromptLibrary(),
        log=CallLog(),
    )
    assert record.state is RunState.FAILED
    assert (
        "pipeline.writer_unit_budget_tokens (20000) plus pipeline.ranking.writer_budget_tokens "
        "(8000) plus pipeline.prior_judgments.budget_tokens (4000)"
    ) in (record.error or "")


async def test_a_cancel_before_ranking_stops_the_run():
    class CancelAfterIngest(NullObserver):
        calls = 0

        async def cancel_requested(self) -> bool:
            self.calls += 1
            return self.calls > 1

    record = await run_report(
        ranked_config(),
        [text_source("src1", *SHORT)],
        RunOptions(value_statement=STATEMENT),
        backends={"fake": FakeBackend()},
        prompts=PromptLibrary(),
        log=CallLog(),
        observer=CancelAfterIngest(),
    )
    assert record.state is RunState.CANCELLED
    assert [s.stage for s in record.stages] == ["ingesting"]


def test_the_ranker_role_needs_an_embeddings_or_rerank_model():
    """Acceptance 1: `roles.ranker` takes a model of kind embeddings or rerank, and no other role
    takes one; unset, the config dumps and hashes as before."""
    assert validate_config(ranked_config()) == []
    assert validate_config(ranked_config("embed-m")) == []
    assert ranked_config().roles.model_for("ranker") == "rerank-m"
    messages = [i.message for i in validate_config(ranked_config("model-a"))]
    assert messages == [
        "role 'ranker' references model 'model-a' of kind chat: it needs kind: embeddings or "
        "kind: rerank"
    ]
    messages = [i.message for i in validate_config(ranked_config("missing"))]
    assert messages == ["role 'ranker' references unknown model 'missing'"]
    roles = {**build_config().roles.model_dump(), "gate": {"model": "embed-m"}}
    messages = [i.message for i in validate_config(build_config(models=RANKER_MODELS, roles=roles))]
    assert messages == [
        "role 'gate' references model 'embed-m' of kind embeddings: it needs a chat model "
        "(kind: chat, the default)"
    ]
    dumped = build_config().model_dump()
    assert "ranker" not in dumped["roles"] and "ranking" not in dumped["pipeline"]
    assert all("kind" not in m for m in dumped["models"].values())
    assert ("ranker", "rerank-m") not in ranked_config().roles.all_roles()
    with pytest.raises(ValidationError):
        build_config(models={"m": {"backend": "fake", "kind": "chatty", "context_window": 4096}})


def test_the_example_config_documents_the_ranker():
    text = (Path(__file__).parents[1] / "corelata.example.yaml").read_text(encoding="utf-8")
    assert "# ranker: { model: ranker }" in text and "kind: rerank" in text


async def test_discovery_and_check_runs_never_rank():
    backend = FakeBackend()
    await discover(
        ranked_config(),
        [text_source("src1", *SHORT)],
        backends={"fake": backend},
        prompts=PromptLibrary(),
        log=CallLog(),
    )
    assert backend.score_requests == []


def _served_config(url: str, kind: str, **roles) -> CorelataConfig:
    return CorelataConfig.model_validate(
        {
            "backends": {"local": {"base_url": url, "timeout_s": 5}},
            "models": {
                "chat": {"backend": "local", "name": "fake-model", "context_window": 32768},
                "rank": {
                    "backend": "local",
                    "name": "fake-model",
                    "kind": kind,
                    "context_window": 8192,
                },
            },
            "roles": {
                **{r: {"model": "chat"} for r in ("gate", "writer", "conveyor", "auditor")},
                "ranker": {"model": "rank"},
                **roles,
            },
            "retry": {"max_attempts": 1},
            "pipeline": PIPELINE,
        }
    )


@pytest.mark.parametrize("kind", ["embeddings", "rerank"])
async def test_end_to_end_against_the_fake_openai_server(kind):
    """The synthetic server answers both endpoints, so a run wires the ranker through the real
    HTTP backend."""
    with FakeOpenAIServer() as server:
        cfg = _served_config(server.base_url, kind)
        backends = build_backends(cfg)
        try:
            record = await run_report(
                cfg,
                [text_source("src1", *SHORT), text_source("src2", *LONG)],
                RunOptions(value_statement=STATEMENT),
                backends=backends,
                prompts=PromptLibrary(),
                log=CallLog(),
            )
        finally:
            for b in backends.values():
                await b.aclose()
        scored = [r for r in server.requests if "messages" not in r]
    assert record.state is RunState.COMPLETED and record.stages[1].ok
    ranking = summarize(record).ranking
    assert ranking is not None and ranking.writer_units[0].ref == "src2/u24"
    assert len(scored) == 2  # 42 units in batches of 32
    key = "input" if kind == "embeddings" else "query"
    assert all(key in r for r in scored)


async def test_a_refused_query_falls_back_over_http():
    with FakeOpenAIServer() as server:
        cfg = _served_config(server.base_url, "rerank")
        backends = build_backends(cfg)
        record = await run_report(
            cfg,
            [text_source("src1", *SHORT)],
            RunOptions(value_statement=f"{STATEMENT} RANKFAIL"),
            backends=backends,
            prompts=PromptLibrary(),
            log=CallLog(),
        )
        await backends["local"].aclose()
    assert record.state is RunState.COMPLETED
    assert "HTTP 400" in (record.stages[1].error or "")


def _post(url: str, body: dict) -> tuple[int, dict]:
    request = urllib.request.Request(
        url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(request) as response:  # noqa: S310 (local URL)
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


@pytest.mark.parametrize("path", ["/rerank", "/v1/rerank", "/v2/rerank", "/reranking"])
def test_the_fake_server_serves_vllm_and_llama_cpp_rerank_paths(path):
    with FakeOpenAIServer() as server:
        root = server.base_url.removesuffix("/v1")
        status, body = _post(
            root + path, {"query": "port expansion", "documents": ["rail", "port expanded"]}
        )
        assert status == 200
        assert [r["index"] for r in body["results"]] == [1, 0]
        status, body = _post(root + path, {"query": "q", "documents": ["a", "b"], "top_n": 1})
        assert len(body["results"]) == 1
        status, body = _post(root + path, {"documents": []})
        assert status == 400
        status, body = _post(root + "/v1/embeddings", {"input": "one text"})
        assert status == 200 and len(body["data"][0]["embedding"]) == EMBEDDING_DIMENSIONS
        status, body = _post(root + "/v1/unknown", {})
        assert status == 404


def test_synthetic_scores_meet_stems_the_lexical_overlap_misses():
    query = "Varna port capacity expansion matters to shippers"
    paraphrase, filler = synthetic_rerank(query, [PARAPHRASE, FILLER[0]])
    assert paraphrase > filler == 0.0
    assert synthetic_embeddings([]) == []
    assert synthetic_embedding("a b c") == [0.0] * EMBEDDING_DIMENSIONS
    with pytest.raises(ValueError, match="RANKFAIL"):
        synthetic_embeddings(["RANKFAIL"])


@pytest.mark.parametrize("kind", ["embeddings", "rerank"])
async def test_doctor_probes_the_ranker_with_one_small_call(tmp_path, kind):
    """Acceptance 6: the ranker's model gets one scoring call as a run sends it, not a chat."""
    with FakeOpenAIServer() as server:
        path = tmp_path / "corelata.yaml"
        data = _served_config(server.base_url, kind).model_dump(mode="json", exclude_none=True)
        data["storage"] = {"path": str(tmp_path / "files")}
        path.write_text(yaml.safe_dump(data), encoding="utf-8")
        report = await run_doctor(path)
        sent = [r for r in server.requests if "messages" not in r]
    check = next(c for c in report.checks if c.name == "model rank")
    assert check.status is CheckStatus.PASS
    assert check.message.startswith(f"{kind} call succeeded (scores ")
    assert len(sent) == 1
    documents = sent[0]["input"][1:] if kind == "embeddings" else sent[0]["documents"]
    assert documents == RANKER_PROBE_DOCUMENTS
    assert not [c for c in report.checks if c.name.startswith("model rank ")]


async def test_doctor_fails_a_ranker_the_server_refuses(tmp_path):
    with FakeOpenAIServer() as server:
        path = tmp_path / "corelata.yaml"
        url = server.base_url.removesuffix("/v1") + "/nothing"
        data = _served_config(url, "rerank").model_dump(mode="json", exclude_none=True)
        data["storage"] = {"path": str(tmp_path / "files")}
        path.write_text(yaml.safe_dump(data), encoding="utf-8")
        backend = FakeBackend(name="local")
        backend.script("rerank", PermanentBackendError("local: HTTP 404: no route"))
        report = await run_doctor(path, backends_factory=lambda cfg: {"local": backend})
    check = next(c for c in report.checks if c.name == "model rank")
    assert check.status is CheckStatus.FAIL
    assert check.message == (
        "rerank call failed: local: HTTP 404: no route; runs fall back to lexical weighting"
    )
    assert "POST rerank under backends.local.base_url" in check.fix


@pytest.mark.parametrize("model", ["rerank-m", "embed-m"])
async def test_the_synthetic_ranker_refuses_rankfail_and_a_rejected_gate_has_no_writer_units(model):
    """A statement the sources cannot support (and that says RANKFAIL) ends at the gate: the
    ranking falls back and the summary lists the gate's units only."""
    backend = FakeBackend()
    record, _ = await _run(
        ranked_config(model), backend=backend, statement="RANKFAIL zebra quantum"
    )
    assert record.state is RunState.GATE_REJECTED
    assert (
        record.stages[1].error
        == "fake: HTTP 400: synthetic ranker refuses a query that says RANKFAIL"
    )
    summary = summarize(record).ranking
    assert summary is not None and summary.gate_units and summary.writer_units == []


async def test_a_scripted_text_is_a_permanent_ranker_error():
    backend = FakeBackend()
    backend.script("embeddings", "no such model")
    record, _ = await _run(ranked_config("embed-m"), backend=backend)
    assert record.stages[1].error == "no such model"


# --- with streaming (CRL-148) ------------------------------------------------------------------


def _streamed(cfg: CorelataConfig, **backend) -> CorelataConfig:
    """`cfg` with every backend streamed (CRL-148)."""
    data = cfg.model_dump(mode="json", exclude_none=True)
    for b in data["backends"].values():
        b.update(stream=True, **backend)
    return CorelataConfig.model_validate(data)


@pytest.mark.parametrize("kind", ["embeddings", "rerank"])
async def test_a_streamed_backend_sends_the_ranker_no_stream_keys(kind):
    """Embeddings and rerank replies are whole JSON bodies: on a backend with `stream: true` the
    scoring calls carry neither `stream` nor `stream_options`, while the chat calls stream, and
    the fake server answers both from one streaming instance."""
    with FakeOpenAIServer(chunk_delay_s=0.001) as server:
        cfg = _streamed(_served_config(server.base_url, kind), total_timeout_s=60)
        backends = build_backends(cfg)
        try:
            record = await run_report(
                cfg,
                [text_source("src1", *SHORT), text_source("src2", *LONG)],
                RunOptions(value_statement=STATEMENT),
                backends=backends,
                prompts=PromptLibrary(),
                log=CallLog(),
            )
        finally:
            for b in backends.values():
                await b.aclose()
        scored = [r for r in server.requests if "messages" not in r]
        chats = [r for r in server.requests if "messages" in r]
    assert record.state is RunState.COMPLETED and record.stages[1].ok
    assert scored and all("stream" not in r and "stream_options" not in r for r in scored)
    assert chats and all(r["stream"] is True for r in chats)


@pytest.mark.parametrize("key", ["stream", "stream_options"])
def test_a_ranker_models_request_extra_cannot_inject_the_stream_keys(key):
    models = {**RANKER_MODELS, "rerank-m": {**RANKER_MODELS["rerank-m"], "request_extra": {}}}
    models["rerank-m"]["request_extra"] = {key: True}
    with pytest.raises(ValidationError, match=f"'{key}' cannot be sent from request_extra"):
        build_config(models=models)


@pytest.mark.parametrize("method", ["embeddings", "rerank"])
async def test_total_timeout_s_leaves_a_scoring_call_on_timeout_s(method):
    """A scoring call is a whole reply: `timeout_s` bounds it as on a backend that does not
    stream, and `total_timeout_s`, which bounds a streamed chat reply, does not apply."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if method == "embeddings":
            data = [{"index": i, "embedding": [1.0, float(i)]} for i in range(3)]
            return httpx.Response(200, json={"data": data})
        results = [{"index": i, "relevance_score": 0.5} for i in range(2)]
        return httpx.Response(200, json={"results": results})

    backend = OpenAICompatBackend(
        "gpu-a",
        "http://x/v1",
        transport=httpx.MockTransport(handler),
        stream=True,
        timeout_s=7,
        total_timeout_s=0.001,
    )
    request = ScoreRequest(model="m", query="q", documents=["a", "b"], extra={"truncate": 1})
    await getattr(backend, method)(request)
    await backend.aclose()
    body = json.loads(seen[0].content)
    assert "stream" not in body and "stream_options" not in body and body["truncate"] == 1
    assert seen[0].extensions["timeout"]["read"] == 7


@pytest.mark.parametrize("model", ["rerank-m", "embed-m"])
async def test_with_a_streamed_backend_a_cancel_cuts_the_ranking_stage(model, monkeypatch):
    """The `ranking` stage is cut like every other stage when a backend streams: its batches are
    cancelled, the row records the cut, and the cancel never becomes the lexical fallback."""
    from corelata import pipeline

    monkeypatch.setattr(pipeline, "CANCEL_POLL_S", 0.01)
    cut: list[int] = []

    class Observer(NullObserver):
        cancel = False

        async def cancel_requested(self) -> bool:
            return self.cancel

    observer = Observer()

    class Hangs(FakeBackend):
        async def _hang(self, method: str, request):
            self.score_requests.append((method, request))
            observer.cancel = True
            try:
                await asyncio.Event().wait()  # a server that never answers
            except asyncio.CancelledError:
                cut.append(1)
                raise

        async def embeddings(self, request):
            return await self._hang("embeddings", request)

        async def rerank(self, request):
            return await self._hang("rerank", request)

    backend = Hangs()
    cfg = _streamed(ranked_config(model, ranking={"batch_units": 10}))
    record = await asyncio.wait_for(
        run_report(
            cfg,
            [text_source("src1", *SHORT), text_source("src2", *LONG)],
            RunOptions(value_statement=STATEMENT),
            backends={"fake": backend},
            prompts=PromptLibrary(),
            log=CallLog(),
            observer=observer,
        ),
        5,
    )
    assert record.state is RunState.CANCELLED
    assert [(s.stage, s.ok, s.error) for s in record.stages] == [
        ("ingesting", True, None),
        ("ranking", False, pipeline.CANCELLED_IN_STAGE),
    ]
    assert record.stages[1].output is None  # no lexical ranking was recorded
    assert summarize(record).ranking is None
    assert len(cut) == len(backend.score_requests) == 5  # every batch was cut
    assert [_task(r) for r in backend.requests] == ["digest"]  # the gate was never asked


async def test_doctor_probes_a_ranker_on_a_streamed_backend_without_the_stream_keys(tmp_path):
    """Doctor sends what a run sends: the chat models' probes stream, the ranker's call does
    not."""
    with FakeOpenAIServer() as server:
        path = tmp_path / "corelata.yaml"
        cfg = _streamed(_served_config(server.base_url, "rerank"))
        data = cfg.model_dump(mode="json", exclude_none=True)
        data["storage"] = {"path": str(tmp_path / "files")}
        path.write_text(yaml.safe_dump(data), encoding="utf-8")
        report = await run_doctor(path)
        scored = [r for r in server.requests if "messages" not in r]
        chats = [r for r in server.requests if "messages" in r]
    statuses = {c.name: c.status for c in report.checks}
    assert statuses["model rank"] is CheckStatus.PASS and statuses["model chat"] is CheckStatus.PASS
    assert len(scored) == 1 and "stream" not in scored[0] and "stream_options" not in scored[0]
    assert chats and all(r["stream"] is True for r in chats)
