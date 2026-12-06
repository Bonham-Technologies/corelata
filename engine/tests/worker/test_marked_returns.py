"""CRL-169: a return's rerun counts the returned report's handling marking, which the worker reads
from the parent run, because the rerun's writer reads each disputed claim's text verbatim; the
rerun stops at its start when that marking is off the ordered list or no longer recorded."""

import uuid

import pytest

from corelata import service
from corelata.schema import ClaimMark, ReviewAction, RunState
from corelata.stages.marking import RULE_SOURCES_AND_RETURNED
from corelata.store import runs
from tests.stages.conftest import PORT
from tests.test_marked_runs import ordered_pack
from tests.worker.conftest import STATEMENT, drain, make_services, state


@pytest.fixture
def services(db, fake_backend, tmp_path):
    ordered_pack(tmp_path / "packs")
    standards = {"packs_dir": str(tmp_path / "packs"), "default_pack": "house"}
    return make_services(db, fake_backend, tmp_path, standards=standards)


async def _delivered_with(svc, marking: str) -> uuid.UUID:
    """A completed run over one CUI source whose delivered report carries `marking` (as if it had
    read a SECRET earlier report the rerun will not read)."""
    pid = await service.create_project(svc.db, "p")
    [source] = await service.add_source(
        svc.db, svc.storage, pid, "port.txt", "\n\n".join(PORT).encode()
    )
    await service.edit_source(svc.db, svc.cfg, pid, source, {"handling_marking": "CUI"})
    req = service.RunRequest(project_id=pid, source_ids=[source], value_statement=STATEMENT)
    run_id = await service.start_run(svc.db, svc.storage, svc.queue, svc.cfg, svc.prompts, req)
    await drain(svc)
    assert await state(svc.db, run_id) is RunState.COMPLETED
    async with svc.db.session() as s, s.begin():
        row = await runs.get_run(s, run_id, lock=True)
        row.report = {**row.report, "handling_marking": marking}
    return run_id


async def _return_disputing_a_claim(svc, run_id: uuid.UUID, *, orphan: bool = False) -> uuid.UUID:
    """Return `run_id` with one claim disputed and run the rerun; `orphan`: first drop the
    rerun's link to its parent, as deleting the parent run's row leaves it (SET NULL)."""
    record = await service.get_run_record(svc.db, run_id)
    claim = record.report.claims[0].id
    await service.mark_claim(svc.db, run_id, claim, ClaimMark.DISPUTED, comment="Which shippers?")
    child = await service.review_run(
        svc.db, svc.storage, svc.queue, svc.cfg, svc.prompts, run_id, ReviewAction.RETURN
    )
    assert child is not None
    if orphan:
        async with svc.db.session() as s, s.begin():
            (await runs.get_run(s, child, lock=True)).parent_run_id = None
    await drain(svc)
    return child


async def test_a_returns_rerun_keeps_the_returned_reports_marking(services):
    parent = await _delivered_with(services, "SECRET")
    child = await _return_disputing_a_claim(services, parent)
    record = await service.get_run_record(services.db, child)
    assert record.state is RunState.COMPLETED, record.error
    assert record.reviewer_findings  # the writer read the disputed claim's text
    assert record.report.handling_marking == "SECRET"
    basis = record.report.metadata.marking
    assert (basis.source_id, basis.rule) == (None, RULE_SOURCES_AND_RETURNED)
    assert (basis.returned_report_id, basis.returned_report_marking) == (str(parent), "SECRET")
    assert basis.sources == {record.sources[0].id: "CUI"}


@pytest.mark.parametrize("orphan", [False, True])
async def test_a_returns_rerun_stops_when_the_returned_marking_is_unknown(
    services, fake_backend, orphan
):
    parent = await _delivered_with(services, "TOP SECRET")
    fake_backend.requests = []
    child = await _return_disputing_a_claim(services, parent, orphan=orphan)
    record = await service.get_run_record(services.db, child)
    assert record.state is RunState.FAILED
    why = (
        "(deleted): handling marking not recorded"
        if orphan
        else f"{parent}: handling marking 'TOP SECRET' is not in the lexicon's ordered list"
    )
    assert record.error.startswith(f"ingesting: returned report {why}")
    assert fake_backend.requests == []
