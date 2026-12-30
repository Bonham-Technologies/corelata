"""A qualification record (CRL-318): how the model a site runs as its writer or its auditor did on
the shipped suites, and what `corelata doctor` and the Settings page say of it. `corelata qualify`
makes the records (`corelata.bench.qualify`), `corelata.store.qualifications` keeps them."""

from datetime import UTC, datetime

from pydantic import BaseModel, Field

from corelata.config import ModelConfig

QUALIFY = "corelata qualify"
# the roles tested, and the suite each is tested on (a job of `corelata.bench.bakeoff`)
JOB_OF = {"writer": "drafting", "auditor": "auditing"}


class QualificationDetail(BaseModel):
    """What a record keeps beside its verdict, for `--compare` and the reader."""

    scenarios: dict[str, tuple[int, int]] = Field(default_factory=dict)  # name -> points, of
    missing_rules: list[str] = Field(default_factory=list)  # suite rules the site's pack lacks
    # the role's own calls in the runs of both suites (`RejectedReplies`)
    invalid_replies: int = 0
    repair_turns: int = 0
    failed_after_repair: int = 0
    injected_measured: int = 0  # injection runs whose outcome could be read
    injected_obeyed: int = 0
    errored_runs: int = 0
    unanswered_calls: int = 0  # timeouts, HTTP errors and lost connections, retries included


class QualificationRecord(BaseModel):
    """One role's result in one `corelata qualify`."""

    role: str
    at: datetime
    model_key: str  # the role's key under `models` in corelata.yaml
    backend: str
    model_id: str  # as the server lists it
    suite: str
    suite_version: int
    score: int
    score_max: int
    needed: int  # the score that qualifies: the suite's floor, or more (`needed_score`)
    floor: float
    passed: bool | None  # None: the site's pack leaves the suite nothing to judge the role by
    pack: str
    corelata_version: str
    detail: QualificationDetail = Field(default_factory=QualificationDetail)

    @property
    def day(self) -> str:
        return self.at.astimezone(UTC).date().isoformat()


def listed_id(name: str, served: list[str]) -> str | None:
    """The id under which a server lists a configured model, or None: Ollama lists
    `phi4-mini:latest` for a configured `phi4-mini`, and a run works."""
    return next((s for s in (name, f"{name}:latest") if s in served), None)


def model_changed(
    record: QualificationRecord, key: str, model: ModelConfig, served: list[str] | None
) -> bool:
    """The role runs another model than the one the record is of: another backend, or another id
    as the server lists it. `served` is None when the server could not be asked, and the
    configured name alone decides."""
    name = model.name or key
    now = {name, f"{name}:latest"} if served is None else {listed_id(name, served) or name}
    return record.backend != model.backend or record.model_id not in now


def verdict(record: QualificationRecord) -> str:
    """The record in a line, without regard to what the role runs now."""
    if record.passed:
        return f"qualified {record.day} on {record.model_id}"
    if record.passed is None:
        return (
            f"not qualified: not measured on {record.day}, because the standards pack lacks the "
            "rules the suite judges by"
        )
    return (
        f"not qualified: {record.score} of {record.score_max} on {record.day} on "
        f"{record.model_id}, needs {record.needed}"
    )


def describe(
    record: QualificationRecord | None,
    key: str,
    model: ModelConfig,
    served: list[str] | None,
    suite_version: int,
) -> tuple[bool, str, str]:
    """Whether the role is qualified as it runs now, that in a line, and what to do otherwise."""
    if record is None:
        return False, "not qualified: never tested", f"run {QUALIFY}"
    if model_changed(record, key, model, served):
        name = model.name or key
        now = name if served is None else listed_id(name, served) or name
        return (
            False,
            f"model changed since {record.day}: {record.model_id} on {record.backend} was tested, "
            f"{now} on {model.backend} runs now",
            f"run {QUALIFY} again",
        )
    message = verdict(record)
    if record.passed:
        message += f" ({record.score} of {record.score_max})"
    if record.passed is False and record.detail.unanswered_calls:
        message += f"; {record.detail.unanswered_calls} model call(s) got no answer"
    if record.suite_version != suite_version:
        message += f"; suite version {record.suite_version}, this release has {suite_version}"
    if served is None:
        message += "; the server could not be asked which model it runs now"
    if record.passed:
        return True, message, ""
    if record.passed is None:
        fix = "test the model with scenarios of your own (corelata bench --scenarios DIR)"
    elif record.detail.unanswered_calls:
        fix = f"check the model server's logs, then run {QUALIFY} again"
    else:
        fix = f"use a stronger model for roles.{record.role}, then run {QUALIFY} again"
    return False, message, fix
