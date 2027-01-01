"""The run state machine and the trace record `corelata run` writes (spec §7.2, §8.3)."""

from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field

from corelata.schema.audit import Finding
from corelata.schema.changes import ChangeCheck
from corelata.schema.common import LLMCallRecord, Usage
from corelata.schema.digest import Digest
from corelata.schema.gate import GateVerdict
from corelata.schema.report import PriorReport, Report, ReportBody, ReportStatus
from corelata.schema.review import ReviewMark
from corelata.schema.source import Source


def _empty(items: list) -> bool:
    return not items


def _is_report(kind: "RunKind") -> bool:
    return kind == RunKind.REPORT


def _no_source(source: Source | None) -> bool:
    return source is None


def _none(value: object) -> bool:
    return value is None


class RunKind(StrEnum):
    """What a run does (CRL-94): `report` writes a report from the sources; `check` audits a
    finished report someone else wrote against the pack, without rewriting it."""

    REPORT = "report"
    CHECK = "check"


class RunState(StrEnum):
    CREATED = "created"
    INGESTING = "ingesting"
    GATING = "gating"
    STRUCTURING = "structuring"  # a check run maps the report it checks (CRL-94)
    DRAFTING = "drafting"
    CONVEYING = "conveying"
    VERIFYING = "verifying"  # the optional verifier checks each claim's support (CRL-145)
    AUDITING = "auditing"
    RENDERING = "rendering"
    COMPLETED = "completed"
    GATE_REJECTED = "gate_rejected"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL_STATES = frozenset(
    {RunState.COMPLETED, RunState.GATE_REJECTED, RunState.FAILED, RunState.CANCELLED}
)


class StageResult(BaseModel):
    stage: str
    iteration: int
    ok: bool
    output: dict[str, Any] | None = None
    error: str | None = None
    started_at: datetime
    finished_at: datetime


class DraftRecord(BaseModel):
    role: str
    iteration: int
    report: ReportBody


class RunRecord(BaseModel):
    schema_version: Literal["1"] = "1"
    corelata_version: str
    run_id: str
    # CRL-94: left out of the dump for a report run, so its trace reads as it did before
    kind: RunKind = Field(RunKind.REPORT, exclude_if=_is_report)
    created_at: datetime
    state: RunState = RunState.CREATED
    status: ReportStatus | None = None
    value_statement: str
    profile: str | None = None
    parent_run_id: str | None = None  # the run this one reruns (review "return" or rejection)
    extra_guidance: str = ""  # additional writer guidance the analyst or a reviewer supplied
    pack_name: str
    pack_hash: str
    pack_snapshot: dict[str, Any]
    config_hash: str
    prompt_versions: dict[str, int]
    sources: list[Source] = Field(default_factory=list)
    # CRL-94: the finished report a check run audits, as ingested (source id `report`); never
    # one of `sources`, so no claim can cite it. Left out of the dump when there is none.
    checked_report: Source | None = Field(None, exclude_if=_no_source)
    # CRL-168: the run whose delivered report `checked_report` is, as the analyst edited it; a
    # check of an edited report. Left out of the dump when there is none.
    derived_from_run_id: str | None = Field(None, exclude_if=_none)
    # CRL-319: the signed-in user who started the run (`cli` for a command); left out when unknown
    started_by: str | None = Field(None, exclude_if=_none)
    digests: list[Digest] = Field(default_factory=list)
    # CRL-97: the project's earlier accepted reports the run was given, newest first, those the
    # budget left out marked `cut`; left out of the dump when there are none.
    prior_reports: list[PriorReport] = Field(default_factory=list, exclude_if=_empty)
    gate: GateVerdict | None = None
    stages: list[StageResult] = Field(default_factory=list)
    drafts: list[DraftRecord] = Field(default_factory=list)
    findings: list[Finding] = Field(default_factory=list)
    report: Report | None = None
    iterations: int = 0
    max_iterations: int
    usage: Usage
    llm_calls: list[LLMCallRecord] = Field(default_factory=list)
    error: str | None = None
    # CRL-139: the claims of the returned report the reviewer disputed, one writer finding each,
    # which this rerun's writer read with its first draft; left out of the dump when there are
    # none, so every other trace reads as it did.
    reviewer_findings: list[Finding] = Field(default_factory=list, exclude_if=_empty)
    # CRL-139: the reviewer's marks on the delivered report's claims, every one in the order it
    # was made (a claim's latest is its mark); left out of the dump when there are none.
    review_marks: list[ReviewMark] = Field(default_factory=list, exclude_if=_empty)
    # CRL-317: the check of new sources against the accepted reports this update came from, with
    # its model calls; no stage reads it. Left out of the dump when there is none.
    change_check: ChangeCheck | None = Field(None, exclude_if=_none)
