"""CRL-338: a part of a long source whose digest request was answered before is read from the
host's store and not sent. What makes a request the same, and what makes a stored answer fit."""

import json
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from corelata.llm.agent import PromptSize
from corelata.schema import DigestMaker
from corelata.stages.digest import run_digests
from corelata.stages.digest_store import MadeBy, StoredSummary, SummaryKey
from corelata.testing.sources import text_source

WHEN = datetime(2027, 1, 1, 9, 30, tzinfo=UTC)
EARLIER = MadeBy(DigestMaker.SUGGESTION, "d-1", WHEN)
SMALL = {"digest_threshold_tokens": 500, "digest_chunk_tokens": 500}
MODEL = {"backend": "fake", "context_window": 32768, "name": "fake-model"}


class MemoryStore:
    """A host's store as one execution sees it: `rows` by request, whatever the source is called
    in the run that asks. What it is given is an earlier suggestion's for the next execution."""

    def __init__(self) -> None:
        self.rows: dict[str, StoredSummary] = {}

    async def find(self, keys):
        return {k: self.rows[k.key] for k in keys if k.key in self.rows}

    async def keep(self, key: SummaryKey, summary: StoredSummary) -> None:
        self.rows[key.key] = replace(summary, made_by=EARLIER)


def long_source(source_id="src1", n=40, **kw):
    return text_source(
        source_id,
        *[f"Paragraph {i} about Varna port traffic and finance." for i in range(n)],
        **({"name": "port.txt"} | kw),
    )


def config(make_config, *, pipeline=None, backend=None, **model):
    return make_config(
        pipeline=SMALL | (pipeline or {}),
        backends={"fake": {"base_url": "http://fake.local/v1"} | (backend or {})},
        models={"model-a": MODEL | model, "model-b": MODEL},
    )


async def test_a_part_answered_before_is_not_sent_again(make_ctx, make_config, fake_backend):
    store = MemoryStore()
    cfg = config(make_config)
    first = make_ctx(long_source(), cfg=cfg, digest_store=store)
    made = await run_digests(first)
    assert len(fake_backend.requests) == 2 and len(store.rows) == 2
    assert made["src1"].reused == [] and "reused" not in made["src1"].model_dump()

    second = make_ctx(long_source(), cfg=cfg, digest_store=store)
    read = await run_digests(second)
    assert len(fake_backend.requests) == 2
    assert read["src1"].sections == made["src1"].sections
    assert [(r.part, r.of, r.made_by, r.made_by_id) for r in read["src1"].reused] == [
        (1, 2, DigestMaker.SUGGESTION, "d-1"),
        (2, 2, DigestMaker.SUGGESTION, "d-1"),
    ]
    assert {(r.made_at, r.model, r.backend) for r in read["src1"].reused} == {
        (WHEN, "fake-model", "fake")
    }
    log = second.runner.log
    assert log.records == [] and log.usage().calls == 0 and log.sizes == []
    assert log.stored_sizes == first.runner.log.sizes  # what the cut check reads (CRL-239)
    # no model is told where a summary came from
    second.digests = read
    first.digests = made
    assert second.digest_payload() == first.digest_payload()


async def test_a_stage_tried_again_counts_a_stored_size_once(make_ctx, make_config):
    store = MemoryStore()
    cfg = config(make_config)
    await run_digests(make_ctx(long_source(), cfg=cfg, digest_store=store))
    ctx = make_ctx(long_source(), cfg=cfg, digest_store=store)
    await run_digests(ctx)
    await run_digests(ctx)
    assert len(ctx.runner.log.stored_sizes) == 2


async def test_only_the_parts_without_an_answer_are_sent(make_ctx, make_config, fake_backend):
    store = MemoryStore()
    cfg = config(make_config)
    await run_digests(make_ctx(long_source(), cfg=cfg, digest_store=store))
    del store.rows[next(reversed(store.rows))]
    ctx = make_ctx(long_source(), cfg=cfg, digest_store=store)
    digest = (await run_digests(ctx))["src1"]
    assert len(fake_backend.requests) == 3
    assert [r for s in digest.sections for r in s.unit_refs] == ctx.sources[0].refs()
    assert len(digest.reused) == 1 and len(ctx.runner.log.records) == 1


async def test_without_a_store_every_request_is_sent(make_ctx, make_config, fake_backend):
    cfg = config(make_config)
    for _ in range(2):
        digest = (await run_digests(make_ctx(long_source(), cfg=cfg)))["src1"]
        assert digest.reused == []
    assert len(fake_backend.requests) == 4


@pytest.mark.parametrize(
    "changed",
    [
        {"name": "other-model"},
        {"structured_output": "json_object"},
        {"temperature": 0.7},
        {"request_extra": {"top_k": 5}},
        {"bytes_per_token": 2.4},
        {"pipeline": {"digest_chunk_tokens": 510}},
        {"backend": {"base_url": "http://elsewhere.local/v1"}},
        {"backend": {"kind": "a_plugin"}},
    ],
    ids=str,
)
async def test_what_shapes_the_answer_makes_another_request(
    make_ctx, make_config, fake_backend, changed
):
    store = MemoryStore()
    await run_digests(make_ctx(long_source(), cfg=config(make_config), digest_store=store))
    before = len(fake_backend.requests)
    digests = await run_digests(
        make_ctx(long_source(), cfg=config(make_config, **changed), digest_store=store)
    )
    assert digests["src1"].reused == []
    assert len(fake_backend.requests) - before == len(store.rows) - 2 >= 2


async def test_another_server_makes_another_request(make_ctx, make_config, fake_backend):
    store = MemoryStore()
    backends = {name: {"base_url": "http://fake.local/v1"} for name in ("fake", "twin")}
    for name in backends:
        cfg = make_config(
            pipeline=SMALL,
            backends=backends,
            models={"model-a": MODEL | {"backend": name}, "model-b": MODEL},
        )
        ctx = make_ctx(long_source(), cfg=cfg, digest_store=store)
        ctx.runner._backends = dict.fromkeys(backends, fake_backend)
        assert (await run_digests(ctx))["src1"].reused == []
    assert len(store.rows) == 4


async def test_another_prompt_text_makes_another_request(
    make_ctx, make_config, fake_backend, tmp_path
):
    """An override of the digest prompt in `prompts_dir`, as an upgrade's new wording."""
    store = MemoryStore()
    cfg = config(make_config)
    await run_digests(make_ctx(long_source(), cfg=cfg, digest_store=store))
    (tmp_path / "digest").mkdir()
    (tmp_path / "digest" / "v1.j2").write_text("Summarise each part in one line.")
    cfg = cfg.model_copy(update={"prompts_dir": tmp_path})
    digests = await run_digests(make_ctx(long_source(), cfg=cfg, digest_store=store))
    assert digests["src1"].reused == [] and len(fake_backend.requests) == 4


async def test_a_changed_or_suspect_passage_is_another_request(make_ctx, make_config, fake_backend):
    store = MemoryStore()
    cfg = config(make_config)
    await run_digests(make_ctx(long_source(), cfg=cfg, digest_store=store))
    for change in ({"text": "Paragraph 0 about Burgas."}, {"meta": {"suspect": ["override"]}}):
        source = long_source()
        source.units[0] = source.units[0].model_copy(update=change)
        digest = (await run_digests(make_ctx(source, cfg=cfg, digest_store=store)))["src1"]
        assert [r.part for r in digest.reused] == [2]  # the other part is the same as before


async def test_a_source_is_found_under_another_label(make_ctx, make_config, fake_backend):
    """`src1` in a suggestion over it alone, `src2` in a report that lists another one first."""
    store = MemoryStore()
    cfg = config(make_config)
    await run_digests(make_ctx(long_source("src1"), cfg=cfg, digest_store=store))
    other = text_source("src1", "A short note on Burgas.")
    ctx = make_ctx(other, long_source("src2"), cfg=cfg, digest_store=store)
    digest = (await run_digests(ctx))["src2"]
    assert len(fake_backend.requests) == 2 and len(digest.reused) == 2
    assert [r for s in digest.sections for r in s.unit_refs] == ctx.sources[1].refs()


@pytest.mark.parametrize(
    ("summary", "label", "reused"),
    [
        ("Traffic rose, see src1/u3.", "src2", False),
        ("Traffic rose, see src1/u3.", "src1", True),
        ("Traffic rose, see src12.", "src2", True),
        ("Traffic rose.", "src2", True),
    ],
)
async def test_a_summary_that_names_its_old_label_is_not_read_under_another(
    make_ctx, make_config, fake_backend, summary, label, reused
):
    store = MemoryStore()
    cfg = config(make_config, pipeline={"digest_chunk_tokens": 4000})
    source = long_source("src1")
    answer = {"sections": [{"summary": summary, "unit_refs": source.refs()}]}
    fake_backend.script("digest", json.dumps(answer))
    await run_digests(make_ctx(source, cfg=cfg, digest_store=store))
    digest = (await run_digests(make_ctx(long_source(label), cfg=cfg, digest_store=store)))[label]
    assert bool(digest.reused) is reused
    assert len(fake_backend.requests) == (1 if reused else 2)


@pytest.mark.parametrize(
    "sections",
    [
        [{"summary": "s", "unit_refs": ["u1"]}],  # leaves units out
        [{"summary": "s", "unit_refs": ["u1", "u999"]}],
        [{"summary": "s"}],
        "not a list",
    ],
)
async def test_a_stored_answer_is_checked_like_a_fresh_one(
    make_ctx, make_config, fake_backend, sections
):
    store = MemoryStore()
    cfg = config(make_config)
    await run_digests(make_ctx(long_source(), cfg=cfg, digest_store=store))
    first = next(iter(store.rows))
    store.rows[first] = replace(store.rows[first], sections=sections)
    ctx = make_ctx(long_source(), cfg=cfg, digest_store=store)
    digest = (await run_digests(ctx))["src1"]
    assert [r.part for r in digest.reused] == [2] and len(fake_backend.requests) == 3
    assert [r for s in digest.sections for r in s.unit_refs] == ctx.sources[0].refs()


async def test_a_part_keeps_the_sizes_of_its_own_calls(make_ctx, make_config, fake_backend):
    store = MemoryStore()
    fake_backend.script("digest", "not json")  # a repair turn: two calls made the first part
    ctx = make_ctx(long_source(), cfg=config(make_config), digest_store=store)
    await run_digests(ctx)
    kept = [row.sizes for row in store.rows.values()]
    assert sorted(map(len, kept)) == [1, 2]
    assert all(isinstance(size, PromptSize) for sizes in kept for size in sizes)
    assert sorted(ctx.runner.log.sizes, key=repr) == sorted(sum(kept, []), key=repr)
