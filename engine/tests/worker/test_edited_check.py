"""CRL-168: a queued check of a report the analyst edited after delivery carries the delivered
claims' evidence and review marks and audits only the analyst's sentences."""

import io
import json
import uuid

import pytest
from docx import Document
from sqlalchemy import delete

from corelata import service
from corelata.exports import render_outputs
from corelata.overlap import OVERLAP_RULE
from corelata.schema import ClaimMark, RunKind, RunState, SentenceOrigin, Verdict
from corelata.schema.overlap import OVERLAP_STAGE
from corelata.service import InvalidRequestError
from corelata.standards.schema import ResolvedPack
from corelata.store.models import RunSource
from tests.stages.test_overlap_check import MARKER, WIRE
from tests.worker.conftest import drain, submit


def _edited(docx: bytes, old: str, new: str) -> bytes:
    """The delivered DOCX as an analyst saves it after changing `old` to `new` in Word."""
    doc = Document(io.BytesIO(docx))
    [run] = [r for p in doc.paragraphs for r in p.runs if old in r.text]
    run.text = run.text.replace(old, new)
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()


async def _delivered(svc):
    run_id = await submit(svc)
    assert await drain(svc) == 1
    progress = await service.run_progress(svc.db, run_id)
    assert progress.state is RunState.COMPLETED
    docx = await service.stored_export(svc.db, svc.storage, run_id, "report.docx")
    return run_id, uuid.UUID(progress.project_id), docx


def _start(svc, **fields):
    req = service.RunRequest(
        **{"value_statement": "", "kind": RunKind.CHECK, "source_ids": []} | fields
    )
    return service.start_run(svc.db, svc.storage, svc.queue, svc.cfg, svc.prompts, req)


async def test_a_queued_check_of_an_edited_report_carries_marks_and_audits_the_edit(services):
    delivered, pid, docx = await _delivered(services)
    await service.mark_claim(services.db, delivered, "c1", ClaimMark.CHECKED, actor="ana")
    await service.mark_claim(services.db, delivered, "c2", ClaimMark.DISPUTED, actor="bob")
    edited = _edited(docx, "a state bank", "a private bank")
    [rid] = await service.add_source(services.db, services.storage, pid, "edited.docx", edited)
    check = await _start(
        services, project_id=pid, report_source_id=rid, derived_from_run_id=delivered
    )
    progress = await service.run_progress(services.db, check)
    assert progress.derived_from_run_id == str(delivered)
    first = await service.run_progress(services.db, delivered)
    assert progress.source_ids == first.source_ids and progress.profile == first.profile
    assert progress.value_statement == first.value_statement
    assert await drain(services) == 1
    progress = await service.run_progress(services.db, check)
    assert progress.state is RunState.COMPLETED, progress.error
    assert [s.stage for s in progress.stages] == [
        "ingesting",
        "structuring",
        "auditing",
        "rendering",
    ]
    record = await service.get_run_record(services.db, check)
    assert record.derived_from_run_id == str(delivered)
    edits = record.report.metadata.edits
    assert (edits.unchanged, edits.edited, edits.added, edits.removed) == (3, 1, 0, 0)
    [mine] = [s for s in edits.sentences if s.origin is SentenceOrigin.ANALYST_EDITED]
    assert mine.parent_claim_id == "c2" and "private bank" in mine.text
    marks = await service.review_marks(services.db, check)
    assert [(m.claim_id, m.mark, m.actor) for m in marks.marks] == [
        ("c1", ClaimMark.CHECKED, "ana")
    ]
    assert marks.editable is False  # a check's marks are the delivered run's, carried
    trace = json.loads(
        await service.stored_export(services.db, services.storage, check, "trace.json")
    )
    assert trace["derived_from_run_id"] == str(delivered)
    assert [m["claim_id"] for m in trace["review_marks"]] == ["c1"]
    pack = ResolvedPack.model_validate(record.pack_snapshot)
    again = render_outputs(record, pack, with_claim_ids=False, formats=("json", "md", "html"))
    for name, content in again.items():
        stored = await service.stored_export(services.db, services.storage, check, name)
        assert stored == (content if isinstance(content, bytes) else content.encode()), name


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("other project", "belongs to another project"),
        ("a check", "delivered no report of its own"),
        ("other sources", "uses the sources of run"),
        ("report among sources", "cannot also be one of its sources"),
        ("other profile", "uses the profile of run"),
        ("source deleted", "was deleted since"),
        ("a report run", "derived_from_run_id is for a check"),
    ],
)
async def test_a_check_of_an_edited_report_is_validated(services, case, message):
    delivered, pid, docx = await _delivered(services)
    [rid] = await service.add_source(services.db, services.storage, pid, "edited.docx", docx)
    sources = (await service.run_progress(services.db, delivered)).source_ids
    fields = {"project_id": pid, "report_source_id": rid, "derived_from_run_id": delivered}
    if case == "other project":
        other = await service.create_project(services.db, "q")
        [orid] = await service.add_source(services.db, services.storage, other, "e.docx", docx)
        fields |= {"project_id": other, "report_source_id": orid}
    elif case == "a check":
        fields["derived_from_run_id"] = await _start(services, **fields)
    elif case == "other sources":
        [xid] = await service.add_source(services.db, services.storage, pid, "x.txt", b"Other.")
        fields["source_ids"] = [xid]
    elif case == "report among sources":
        fields["report_source_id"] = uuid.UUID(sources[0])
    elif case == "other profile":
        fields["profile"] = "nope"
    elif case == "source deleted":
        async with services.db.session() as s, s.begin():
            await s.execute(delete(RunSource).where(RunSource.run_id == delivered))
    if case == "a report run":
        del fields["report_source_id"]
        req = service.RunRequest(
            value_statement="Varna", source_ids=[uuid.UUID(sources[0])], **fields
        )
        call = service.start_run(
            services.db, services.storage, services.queue, services.cfg, services.prompts, req
        )
    else:
        call = _start(services, **fields)
    with pytest.raises(InvalidRequestError, match=message):
        await call


async def test_a_queued_check_of_an_edited_report_reads_the_delivered_runs_overlap(services):
    """CRL-277: the worker hands the check the delivered run's `overlap` output, so the edited
    report's key judgment on one overlap group is failed again, at minor by default; the trace
    the API serves copies each source's counts."""
    wire = "\n\n".join(WIRE)
    delivered = await submit(services, f"{wire}\n\n{MARKER}", wire)
    assert await drain(services) == 1
    trace = await service.get_run_trace(services.db, delivered)
    assert [[(c.source_id, c.passages) for c in s.overlaps] for s in trace.summary.sources] == [
        [("src2", 3)],
        [("src1", 3)],
    ]
    progress = await service.run_progress(services.db, delivered)
    pid = uuid.UUID(progress.project_id)
    docx = await service.stored_export(services.db, services.storage, delivered, "report.docx")
    edited = _edited(docx, "covering all sources", "covering every source")
    [rid] = await service.add_source(services.db, services.storage, pid, "edited.docx", edited)
    check = await _start(
        services, project_id=pid, report_source_id=rid, derived_from_run_id=delivered
    )
    assert await drain(services) == 1
    record = await service.get_run_record(services.db, check)
    assert record.state is RunState.COMPLETED, record.error
    assert OVERLAP_STAGE not in [s.stage for s in record.stages]
    [finding] = [f for f in record.findings if f.rule_id == OVERLAP_RULE]
    assert finding.verdict is Verdict.FAIL and finding.severity == "minor"
    assert "key judgment 1 is at high confidence" in finding.evidence


async def test_a_queued_check_of_an_edited_report_keeps_what_was_stated_of_its_sources(services):
    """CRL-278: the delivered report's source line carries the stated processing, so the check
    takes the statements the delivered run was queued with, not what the source says now: the
    line reads as the engine's and the check's exports repeat it. A check of an outside report
    still states nothing."""
    run_id = await submit(services)
    pid = uuid.UUID((await service.run_progress(services.db, run_id)).project_id)
    [sid] = (await service.run_progress(services.db, run_id)).source_ids
    stated = {"processing": "transcribed with Whisper"}
    await service.edit_source(services.db, services.cfg, pid, uuid.UUID(sid), stated)
    delivered = await service.start_run(
        services.db,
        services.storage,
        services.queue,
        services.cfg,
        services.prompts,
        service.RunRequest(project_id=pid, source_ids=[uuid.UUID(sid)], value_statement="Varna"),
    )
    assert await drain(services) == 2
    await service.edit_source(services.db, services.cfg, pid, uuid.UUID(sid), {"processing": "x"})
    docx = await service.stored_export(services.db, services.storage, delivered, "report.docx")
    [rid] = await service.add_source(services.db, services.storage, pid, "report.docx", docx)
    fields = {"project_id": pid, "report_source_id": rid}
    check = await _start(services, derived_from_run_id=delivered, **fields)
    outside = await _start(services, source_ids=[uuid.UUID(sid)], **fields)
    assert await drain(services) == 2
    record = await service.get_run_record(services.db, check)
    assert record.state is RunState.COMPLETED, record.error
    assert [s.stated.values() for s in record.sources] == [stated]
    assert record.report.metadata.edits.added == record.report.metadata.edits.edited == 0
    md = (await service.stored_export(services.db, services.storage, check, "report.md")).decode()
    assert "; processing: transcribed with Whisper (sha256 " in md
    record = await service.get_run_record(services.db, outside)
    assert [s.stated.values() for s in record.sources] == [{}]
