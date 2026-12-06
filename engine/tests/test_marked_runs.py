"""CRL-169: a pack whose lexicon orders its handling markings, end to end: the pack loads and
hashes, a run stops at its start when a source states no marking, and a run whose sources do
state one delivers the most restrictive of their markings with how it was set."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from corelata import service
from corelata.schema import (
    PriorJudgment,
    PriorReport,
    RunKind,
    RunState,
    SourceStatement,
)
from corelata.stages.marking import RULE_SOURCES, RULE_SOURCES_AND_REPORTS
from corelata.standards.loader import (
    PackError,
    find_pack_dir,
    load_pack,
    pack_hash,
    statement_lexicon,
)
from corelata.testing.sources import text_source
from tests.stages.conftest import PORT
from tests.standards.test_loader import write_pack
from tests.test_service import Svc

ORDER = ["UNCLASSIFIED", "CUI", "SECRET"]


def ordered_pack(root: Path, *, profiles: dict | None = None, order: bool = True) -> Path:
    """`house`: the base pack with its own lexicon, listing ORDER, ordered unless `order` is
    false."""
    base = find_pack_dir("icd203-base", None) / "lexicon.yaml"
    lexicon = yaml.safe_load(base.read_text(encoding="utf-8"))
    lexicon["handling_markings"] = ORDER
    if order:
        lexicon["handling_markings_order"] = "least_to_most_restrictive"
    write_pack(
        root,
        "house",
        rules=[],
        extends="icd203-base",
        template=None,
        lexicon=lexicon,
        profiles=profiles,
    )
    return root


@pytest.fixture
def house(tmp_path, make_config):
    ordered_pack(tmp_path / "packs")
    return make_config(standards={"packs_dir": str(tmp_path / "packs"), "default_pack": "house"})


@pytest.fixture
def remembering(tmp_path, make_config):
    """`house` with project memory on, as the example config has it."""
    ordered_pack(tmp_path / "packs")
    return make_config(
        standards={"packs_dir": str(tmp_path / "packs"), "default_pack": "house"},
        pipeline={"prior_judgments": {"max_reports": 3, "budget_tokens": 2000}},
    )


def earlier(run_id: str, marking: str | None) -> PriorReport:
    return PriorReport(
        run_id=run_id,
        title="Varna capacity",
        accepted_at=datetime(2026, 11, 12, 9, tzinfo=UTC),
        key_judgments=[PriorJudgment(text="Varna's capacity will keep growing.", confidence="low")],
        handling_marking=marking,
    )


def marked(source_id: str, marking: str, *texts: str):
    source = text_source(source_id, *(texts or PORT), name=f"{source_id}.txt")
    return source.model_copy(update={"stated": SourceStatement(handling_marking=marking)})


def test_an_unordered_base_pack_hashes_as_before():
    """The base pack declares no order: its lexicon dumps without the key, so its hash, and every
    run's snapshot, is the one before CRL-169."""
    pack = load_pack("icd203-base")
    assert "handling_markings_order" not in pack.model_dump(mode="json")["lexicon"]
    plain = pack.model_copy(
        update={"lexicon": pack.lexicon.model_copy(update={"handling_markings_order": None})}
    )
    assert pack_hash(plain) == pack_hash(pack)


def test_an_ordered_pack_loads_and_hashes_apart(tmp_path):
    ordered_pack(tmp_path / "a")
    ordered_pack(tmp_path / "b", order=False)
    ordered = load_pack("house", packs_dir=tmp_path / "a")
    unordered = load_pack("house", packs_dir=tmp_path / "b")
    assert ordered.lexicon.orders_markings and not unordered.lexicon.orders_markings
    assert pack_hash(ordered) != pack_hash(unordered)


def test_a_profile_may_not_add_markings_to_an_ordered_list(tmp_path):
    profile = {"name": "east", "extends": "house", "lexicon": {"handling_markings": ["X"]}}
    ordered_pack(tmp_path / "a", profiles={"east": profile})
    assert load_pack("house", packs_dir=tmp_path / "a").lexicon.handling_markings == ORDER
    with pytest.raises(PackError, match="profile 'east' adds handling markings to an ordered"):
        load_pack("house", packs_dir=tmp_path / "a", profile="east")
    # without an order a profile's marking is added, and may be stated before a run picks it
    ordered_pack(tmp_path / "b", profiles={"east": profile}, order=False)
    pack = load_pack("house", packs_dir=tmp_path / "b", profile="east")
    assert pack.lexicon.handling_markings == [*ORDER, "X"]
    assert statement_lexicon("house", packs_dir=tmp_path / "b").handling_markings == [*ORDER, "X"]


async def test_a_run_with_an_unmarked_source_stops_at_its_start(run, house, fake_backend):
    record = await run(marked("src1", "CUI"), text_source("src2", "Rail link."), cfg=house)
    assert record.state is RunState.FAILED
    assert record.error == (
        "ingesting: source src2.txt: no handling marking is stated; the pack sets the report's "
        "handling marking from its sources', so state one for every source of the run"
    )
    assert fake_backend.requests == []  # no model was asked anything
    [stage] = record.stages
    assert (stage.stage, stage.ok) == ("ingesting", False)


async def test_a_mix_stops_a_run_without_an_order_too(run, fake_backend):
    record = await run(marked("src1", "UNCLASSIFIED"), text_source("src2", "Rail link."))
    assert record.state is RunState.FAILED
    assert "source src2.txt: no handling marking is stated; another source" in record.error
    assert fake_backend.requests == []


async def test_a_marked_run_delivers_the_derived_marking_with_its_basis(run, house):
    record = await run(
        marked("src1", "SECRET"), marked("src2", "CUI", "Rail link opened."), cfg=house
    )
    assert record.state is RunState.COMPLETED, record.error
    assert record.report.handling_marking == "SECRET"
    basis = record.report.metadata.marking
    assert (basis.marking, basis.source_id, basis.rule) == ("SECRET", "src1", RULE_SOURCES)
    assert basis.sources == {"src1": "SECRET", "src2": "CUI"}  # every source of the run
    drafting = next(s for s in record.stages if s.stage == "drafting")
    assert drafting.output["marking"] == basis.model_dump()
    conveying = next(s for s in record.stages if s.stage == "conveying")
    assert conveying.output["marking"]["marking"] == "SECRET"
    for draft in record.drafts:
        assert draft.report.handling_marking == "SECRET"


async def test_an_earlier_report_raises_the_delivered_banner(run, remembering):
    """The writer quotes the earlier report's judgments in `changes_from_previous`, so a SECRET
    earlier report makes a SECRET report out of CUI sources, and the basis names it."""
    record = await run(
        marked("src1", "CUI"), cfg=remembering, prior_reports=[earlier("r-earlier", "SECRET")]
    )
    assert record.state is RunState.COMPLETED, record.error
    assert record.report.changes_from_previous
    assert record.report.handling_marking == "SECRET"
    basis = record.report.metadata.marking
    assert (basis.source_id, basis.prior_report_id) == (None, "r-earlier")
    assert basis.rule == RULE_SOURCES_AND_REPORTS
    assert basis.prior_reports == {"r-earlier": "SECRET"}
    assert [r.handling_marking for r in record.prior_reports] == ["SECRET"]


async def test_an_earlier_report_off_the_list_stops_the_run_at_its_start(
    run, remembering, fake_backend
):
    record = await run(
        marked("src1", "CUI"), cfg=remembering, prior_reports=[earlier("r-earlier", "TOP SECRET")]
    )
    assert record.state is RunState.FAILED
    assert record.error.startswith(
        "ingesting: earlier report r-earlier: handling marking 'TOP SECRET' is not in the "
        "lexicon's ordered list"
    )
    assert fake_backend.requests == []


async def test_an_unordered_run_records_no_basis(run):
    record = await run(marked("src1", "UNCLASSIFIED"))
    assert record.state is RunState.COMPLETED, record.error
    assert record.report.metadata.marking is None
    assert "marking" not in record.report.metadata.model_dump()
    assert all("marking" not in (s.output or {}) for s in record.stages)


async def test_queueing_a_run_names_each_unmarked_source(db, tmp_path, house):
    svc = Svc(db, tmp_path, house)
    pid = await svc.project()
    a = await svc.source(pid)
    b = await svc.source(pid, text="Rail link opened.", name="rail.txt")
    with pytest.raises(service.InvalidRequestError) as refused:
        await svc.run(pid, [a, b])
    assert "source port.txt: no handling marking is stated" in str(refused.value)
    assert "source rail.txt: no handling marking is stated" in str(refused.value)
    await service.edit_source(svc.db, house, pid, a, {"handling_marking": "SECRET"})
    with pytest.raises(service.InvalidRequestError, match="source rail.txt") as refused:
        await svc.run(pid, [a, b])
    assert "port.txt" not in str(refused.value)
    await service.edit_source(svc.db, house, pid, b, {"handling_marking": "CUI"})
    run_id = await svc.run(pid, [a, b])
    record = await service.get_run_record(svc.db, run_id)
    assert [s.stated.handling_marking for s in record.sources] == ["SECRET", "CUI"]
    with pytest.raises(service.InvalidRequestError, match="'TOP SECRET' is not in the lexicon"):
        await service.edit_source(svc.db, house, pid, b, {"handling_marking": "TOP SECRET"})
    # a check run states nothing over the report it checks, so it needs no marking
    report = await svc.source(pid, text="Key judgment: Varna grew.", name="report.md")
    assert await svc.run(pid, [b], kind=RunKind.CHECK, report_source_id=report)
