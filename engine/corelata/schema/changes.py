"""CRL-317: what new sources change of the project's accepted reports ("What does this change?").
A short job beside discovery; it proposes, and starts no run. What it was given and what it found
are stored on the discovery row and copied to the update run it leads to."""

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, Field

from corelata.schema.common import LLMCallRecord
from corelata.schema.report import Confidence, PriorJudgment, PriorReportRef


def _none(value: object) -> bool:
    return value is None


class DiscoveryKind(StrEnum):
    """What a discovery looks for: `statements` proposes value statements (spec §7.1);
    `changes` checks the sources against the project's accepted reports (CRL-317)."""

    STATEMENTS = "statements"
    CHANGES = "changes"


class ChangeEffect(StrEnum):
    SUPPORTS = "supports"
    CONTRADICTS = "contradicts"
    INDICATOR_OBSERVED = "indicator_observed"


class CheckedAssumption(BaseModel):
    text: str = Field(description="The assumption, as the report states it.")
    if_wrong: str | None = Field(
        None,
        description="What the report says changes if it is wrong, when it says.",
        exclude_if=_none,
    )


class CheckedIndicator(BaseModel):
    text: str = Field(description="The development to watch for, as the report states it.")
    judgment: int | None = Field(
        None,
        description="The key judgment it would move, by number from 1, when the report ties it "
        "to one.",
        exclude_if=_none,
    )


class CheckedReport(PriorReportRef):
    """An accepted report as a check of new sources was given it, or was not (`cut`)."""

    key_judgments: list[PriorJudgment]
    assumptions: list[CheckedAssumption] = Field(default_factory=list)
    indicators: list[CheckedIndicator] = Field(default_factory=list)
    cut: bool = Field(
        False,
        description="Left out of the check for `pipeline.prior_judgments.budget_tokens`, so "
        "nothing is known of its judgments.",
    )


class SourceChange(BaseModel):
    """One thing the new sources say about one accepted key judgment, as the model answers."""

    run_id: str = Field(description="The accepted report's run_id in INPUT_JSON.reports")
    judgment: int = Field(description="The key judgment it bears on, by its number n in the report")
    # no description: OpenAI's strict subset refuses keywords next to a `$ref`
    effect: ChangeEffect
    indicator: int | None = Field(
        None,
        description='With effect "indicator_observed", the number n of the indicator observed; '
        "null otherwise",
    )
    evidence: list[str] = Field(description="Refs of the passages that show it")
    reason: str = Field(description="One sentence saying why")


class ChangesResult(BaseModel):
    changes: list[SourceChange]


class ChangePassage(BaseModel):
    """A passage of a new source, copied so a reader needs nothing else to check a finding."""

    ref: str = Field(description="`src<n>/<unit>`: the check's n-th source and the passage's id.")
    source_name: str
    locator: str
    text: str
    suspect: bool = Field(
        False, description="The passage reads as an instruction to an AI system (CRL-137)."
    )


class JudgmentChangeFound(BaseModel):
    """One finding, with the words it is about, so it reads without the report beside it."""

    run_id: str = Field(description="The accepted report's run.")
    judgment: int = Field(description="The key judgment, by number from 1.")
    judgment_text: str
    confidence: Confidence = Field(description="The confidence the report gives the judgment.")
    effect: ChangeEffect = Field(
        description="`supports`, `contradicts`, or `indicator_observed`: a development the "
        "report said to watch for."
    )
    indicator: str | None = Field(
        None, description="The indicator observed, as the report states it; null otherwise."
    )
    passages: list[ChangePassage]
    reason: str = Field(description="One line: why, in the model's words.")


class ChangeCheckSource(BaseModel):
    id: str = Field(description="`src<n>`, as the findings' refs name it.")
    source_id: str = Field(description="The project source.")
    name: str


class ChangeCheckResult(BaseModel):
    """A completed check of new sources against the project's accepted reports (CRL-317)."""

    check_id: str = Field(description="The discovery that made the check.")
    checked_at: datetime
    sources: list[ChangeCheckSource]
    reports: list[CheckedReport]
    findings: list[JudgmentChangeFound]


class ChangeCheck(ChangeCheckResult):
    """The check an update run came from, as its trace keeps it: with the model calls."""

    llm_calls: list[LLMCallRecord] = Field(default_factory=list)
