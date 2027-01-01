"""The report is structured, never free prose, so every assertion is addressable (spec §8.1)."""

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, Field, create_model, model_validator

from corelata.schema.verify import ClaimVerification


class Confidence(StrEnum):
    HIGH = "high"
    MODERATE = "moderate"
    LOW = "low"


class ClaimKind(StrEnum):
    FACT = "fact"
    JUDGMENT = "judgment"
    ASSUMPTION = "assumption"


class Quote(BaseModel):
    """Words copied verbatim from one of the units a claim cites."""

    # CRL-93: the engine checks that the words appear in that unit (`corelata.quotes`).
    ref: str = Field(
        description="The unit ref the words are copied from, one of the claim's evidence"
    )
    text: str = Field(
        description="Words copied verbatim from that unit: one contiguous span, no ellipses"
    )


def _no_quotes(quotes: list[Quote]) -> bool:
    return not quotes


class ClaimCore(BaseModel):
    """`Claim` without its quotes: the per-call schema a run with `pipeline.evidence_quotes: off`
    sends is built on it (`stages/report_schema.py`), so that schema is the one a run sent before
    quotes existed."""

    id: str = Field(description="Short id such as c1; unique within the report")
    text: str
    kind: ClaimKind
    evidence: list[str] = Field(
        default_factory=list, description="Unit refs (<source_id>/<unit_id>) the claim rests on"
    )
    likelihood_term: str | None = Field(
        None, description="For judgments: the estimative term used, from the lexicon"
    )


class QuotedClaim(ClaimCore):
    """`Claim` without its `derived` marker (CRL-232): the per-call schema a run with quotes sends
    to the conveyor and the structurer is built on it, so theirs is the one sent before the
    marker existed; only the writer is asked for it."""

    # An empty list is left out of every dump, so a draft without quotes serialises exactly as
    # it did before quotes existed (a trace, a payload, report.json).
    quotes: list[Quote] = Field(
        default_factory=list,
        description="Verbatim spans of the cited units that support the claim",
        exclude_if=_no_quotes,
    )


def _none(value: object) -> bool:
    return value is None


class Claim(QuotedClaim):
    # CRL-232: the writer's answer to whether the claim states a figure it worked out from figures
    # in its cited units; the figure check takes such a figure as derived only when the
    # arithmetic checks out (`corelata.figures`). None is no answer: a record from before the
    # marker, a claim the structurer mapped or an edited sentence, for which the check infers
    # derivation from the claim's wording as it did before. None is left out of every dump, so
    # such a claim serialises exactly as it did before the marker existed.
    derived: bool | None = Field(
        None,
        description="true only when the claim states a figure computed from figures in its "
        "cited units (a sum, difference, share or percent change); false otherwise",
        exclude_if=_none,
    )


class KeyJudgment(BaseModel):
    text: str
    confidence: Confidence
    claim_ids: list[str]


def _blank(value: str) -> bool:
    return not value


class SourceEntryCore(BaseModel):
    """`SourceEntry` without the CRL-96 details: the per-call schema a pack whose lexicon has no
    `source_access` list sends is built on it, so that schema is the one sent before them."""

    source_id: str
    descriptor: str = Field(description="A source descriptor phrase from the lexicon")
    reliability_note: str = ""


class SourceEntry(SourceEntryCore):
    # CRL-96 (ICD 206 D.3.a(6), D.3.c): what a source reference citation says about the source
    # besides its descriptor. A blank value is left out of every dump, so an entry without them
    # serialises exactly as it did before they existed.
    date_of_information: str = Field(
        "",
        description="When the source's information was issued or current, as precisely as the "
        "source says (2026-08-10, July 2026); empty when unknown",
        exclude_if=_blank,
    )
    origin: str = Field(
        "",
        description="Who originated, authored or published the information; empty when unknown",
        exclude_if=_blank,
    )
    access: str = Field(
        "",
        description="The source's access to what it reports, a term from the lexicon's "
        "source_access",
        exclude_if=_blank,
    )

    def details(self) -> tuple[str, str, str]:
        return (self.date_of_information, self.origin, self.access)


class SourceSummaryStatement(BaseModel):
    """ICD 206 D.3.d: the sources considered together (CRL-96)."""

    strengths_and_weaknesses: str = Field(
        description="Strengths and weaknesses of the source base as a whole"
    )
    key_sources: list[str] = Field(
        default_factory=list, description="Ids of the sources the key judgments depend on most"
    )
    corroboration: str = Field(
        description="Which sources corroborate one another and which conflict, naming them; "
        "say so when none conflict"
    )
    conflicting_sources: list[str] = Field(
        default_factory=list,
        description="Ids of the sources whose reporting conflicts with another source's; empty "
        "when none conflict",
    )


class Paragraph(BaseModel):
    text: str
    claim_ids: list[str] = Field(default_factory=list)


class Section(BaseModel):
    heading: str
    paragraphs: list[Paragraph]


# `Alternative` without the hypotheses matrix's fields (CRL-149): the per-call schema a template
# without the `hypotheses_matrix` section sends is built on it (`stages/report_schema.py`), so
# that schema is the one sent before the matrix existed. No docstring: the per-call schema's
# `Alternative` never had a description.
class AlternativeCore(BaseModel):
    hypothesis: str
    assessment: str
    claim_ids: list[str] = Field(default_factory=list)


def _no_ids(ids: list[str]) -> bool:
    return not ids


def _unset(flag: bool) -> bool:
    return not flag


_CONSISTENT = "Ids of the claims consistent with this hypothesis"
_INCONSISTENT = "Ids of the claims inconsistent with this hypothesis"


class Alternative(AlternativeCore):
    # CRL-149: the alternative's column of the hypotheses matrix, asked for when the template
    # has a `hypotheses_matrix` section. Empty lists and an unset flag are left out of every
    # dump, so an alternative without them serialises exactly as it did before they existed.
    consistent: list[str] = Field(default_factory=list, description=_CONSISTENT, exclude_if=_no_ids)
    inconsistent: list[str] = Field(
        default_factory=list,
        description=f"{_INCONSISTENT}: the evidence that tells it apart from the main judgment",
        exclude_if=_no_ids,
    )
    no_discriminating_evidence: bool = Field(
        False,
        description="True only when no claim is inconsistent with this hypothesis, so nothing "
        "in the evidence tells it apart from the main judgment",
        exclude_if=_unset,
    )


class HypothesisEvidence(BaseModel):
    """The main judgment's column of the hypotheses matrix (CRL-149): how the claims bear on the
    report's main judgment, its first key judgment."""

    consistent: list[str] = Field(default_factory=list, description=_CONSISTENT)
    inconsistent: list[str] = Field(default_factory=list, description=_INCONSISTENT)


class ChangeKind(StrEnum):
    CONSISTENT = "consistent"
    CHANGED = "changed"


class JudgmentChange(BaseModel):
    """How the report stands against one key judgment of an earlier accepted report of its
    project (CRL-97, ICD 203 D.6.e(7))."""

    prior_run_id: str = Field(description="The earlier report's run_id in INPUT_JSON.prior_reports")
    prior_judgment: str = Field(description="The earlier key judgment, as it was stated")
    change: ChangeKind
    explanation: str = Field(
        description="What in this report agrees with the earlier judgment or departs from it, "
        "and why"
    )
    claim_ids: list[str] = Field(default_factory=list)


def _empty(items: list | dict) -> bool:
    return not items


class ReportBodyCore(BaseModel):
    """`ReportBody` without `changes_from_previous` (CRL-97) or `source_summary` (CRL-96): the
    per-call schema (`stages/report_schema.py`) is built on it, or on `ReportBodyWithChanges`,
    and adds a source summary only when the template has that section, so a run without earlier
    reports or a source summary sends the schema a run sent before either existed."""

    title: str
    handling_marking: str
    key_judgments: list[KeyJudgment]
    scope_note: str
    sources: list[SourceEntry]
    analysis: list[Section]
    alternatives: list[Alternative]
    gaps_and_indicators: list[str]
    claims: list[Claim]

    @model_validator(mode="after")
    def _claim_ids_resolve(self) -> "ReportBodyCore":
        seen: set[str] = set()
        for c in self.claims:
            if c.id in seen:
                raise ValueError(f"duplicate claim id '{c.id}'")
            seen.add(c.id)
        for cid in sorted(self.referenced_claim_ids()):
            if cid not in seen:
                raise ValueError(f"unknown claim id '{cid}'")
        return self

    def referenced_claim_ids(self) -> set[str]:
        ids: set[str] = set()
        for kj in self.key_judgments:
            ids.update(kj.claim_ids)
        for section in self.analysis:
            for p in section.paragraphs:
                ids.update(p.claim_ids)
        for alt in self.alternatives:
            ids.update(alt.claim_ids)
        return ids

    def unsourced_claims(self) -> list[Claim]:
        return [c for c in self.claims if not c.evidence]


class ReportBodyWithChanges(ReportBodyCore):
    """`ReportBody` without `source_summary`: the per-call schema a run with earlier reports
    sends is built on it."""

    # CRL-97: asked for only when the run read earlier accepted reports; an empty list is left
    # out of every dump, so a report without it serialises as it did before.
    changes_from_previous: list[JudgmentChange] = Field(
        default_factory=list,
        description="How the key judgments stand against those of the project's earlier reports",
        exclude_if=_empty,
    )

    def referenced_claim_ids(self) -> set[str]:
        ids = super().referenced_claim_ids()
        for change in self.changes_from_previous:
            ids.update(change.claim_ids)
        return ids


def _no_summary(summary: SourceSummaryStatement | None) -> bool:
    return summary is None


class KeyAssumption(BaseModel):
    """A key assumption stated with what changes if it is wrong (CRL-147, ICD 203 D.6.e(3)):
    asked for when the template has an `assumptions` section."""

    claim_id: str = Field(description='The id of the claim of kind "assumption" this entry states')
    if_wrong: str = Field(
        description="What changes in the analysis, and in which judgments, if the assumption "
        "proves wrong"
    )
    affects_key_judgments: list[int] = Field(
        default_factory=list,
        description="The key judgments that rest on the assumption, by number: 1 for the first "
        "in key_judgments",
    )


class IndicatorMoves(StrEnum):
    JUDGMENT = "judgment"
    ALTERNATIVE = "alternative"


class Indicator(BaseModel):
    """A development to watch for, tied to the judgment it would move (CRL-147, ICD 203
    D.6.e(4)): asked for when the template has an `indicators` section."""

    text: str = Field(description="An observable development to watch for")
    # no description: OpenAI's strict subset refuses keywords next to a `$ref`
    moves: IndicatorMoves
    ref: int = Field(
        description='What it would move, by number: with moves "judgment" a key judgment (1 for '
        'the first in key_judgments), with moves "alternative" an alternative hypothesis (1 for '
        "the first in alternatives)"
    )


class ReportBody(ReportBodyWithChanges):
    """What the writer and conveyor produce. `Report` adds engine-owned metadata."""

    # CRL-96: present when the template has a `source_summary` section; None is left out of every
    # dump, so a report without one serialises exactly as it did before the section existed.
    source_summary: SourceSummaryStatement | None = Field(None, exclude_if=_no_summary)
    # CRL-147: asked for when the template has an `assumptions` or an `indicators` section; an
    # empty list is left out of every dump, so a report without them serialises exactly as it
    # did before the sections existed.
    assumptions: list[KeyAssumption] = Field(
        default_factory=list,
        description='One entry for each claim of kind "assumption": what changes if it is wrong',
        exclude_if=_empty,
    )
    indicators: list[Indicator] = Field(
        default_factory=list,
        description="Developments that would move a key judgment or an alternative; at least "
        "one for each key judgment below high confidence",
        exclude_if=_empty,
    )
    # CRL-149: asked for when the template has a `hypotheses_matrix` section, with each
    # alternative's `consistent`, `inconsistent` and `no_discriminating_evidence`; None is left
    # out of every dump, so a report without it serialises exactly as it did before.
    main_judgment_evidence: HypothesisEvidence | None = Field(
        None,
        description="How the claims bear on the main judgment, the first key judgment",
        exclude_if=_none,
    )


# CRL-169: a writer or conveyor reply when the pack orders its handling markings. The per-call
# schema does not ask for the marking, so the reply is parsed without it (a stray one the model
# sends is ignored) and the engine sets it (`stages.marking`). Named like `ReportBody`, as the
# request names its schema after the type it parses.
UnmarkedReportBody = create_model(
    "ReportBody",
    __base__=ReportBody,
    __doc__=ReportBody.__doc__,
    handling_marking=(str, ""),
)


class MarkingBasis(BaseModel):
    """How the engine set the report's handling marking (CRL-169): the marking, the rule, the
    source whose stated marking decided it (the first in run order with that marking), the
    stated marking of every source of the run and the marking of every earlier report the writer
    read. When no source carries the marking an earlier report decided it: `source_id` is None
    and `prior_report_id` names that report (the first, newest first, with the marking). On a
    return's rerun, whose writer reads the disputed claims' text, the returned report's run id and
    marking are counted too; when neither a source nor an earlier report carries the marking, the
    returned report decided it (`source_id` and `prior_report_id` both None)."""

    marking: str
    source_id: str | None
    rule: str
    sources: dict[str, str]
    prior_reports: dict[str, str] = Field(default_factory=dict, exclude_if=_empty)
    prior_report_id: str | None = Field(None, exclude_if=_none)
    returned_report_id: str | None = Field(None, exclude_if=_none)
    returned_report_marking: str | None = Field(None, exclude_if=_none)


class ReportStatus(StrEnum):
    CLEAN = "clean"
    FINDINGS_OPEN = "findings_open"


class PriorReportRef(BaseModel):
    """An earlier accepted report of the run's project (CRL-97): its run id, title and when it
    was accepted."""

    run_id: str
    title: str
    accepted_at: datetime


class PriorJudgment(BaseModel):
    text: str
    confidence: Confidence


class PriorReport(PriorReportRef):
    """An earlier accepted report as a run was given it (CRL-97): its key judgments, and whether
    `pipeline.prior_judgments.budget_tokens` left it out (`cut`, oldest first)."""

    key_judgments: list[PriorJudgment]
    cut: bool = False
    # CRL-169: the earlier report's handling marking, which raises the new report's when the pack
    # orders its markings; left out when unknown (every record before it).
    handling_marking: str | None = Field(None, exclude_if=_none)


class SentenceOrigin(StrEnum):
    """Who wrote a sentence of a report an analyst edited after delivery (CRL-168)."""

    MODEL = "model"  # as Corelata delivered it
    ANALYST_EDITED = "analyst_edited"  # the analyst rewrote a delivered sentence
    ANALYST_ADDED = "analyst_added"  # the analyst wrote it; nothing delivered was in its place


class EditedSentence(BaseModel):
    """One sentence of the edited report, in the report's order (CRL-168)."""

    text: str = Field(description="The sentence as the edited report has it.")
    origin: SentenceOrigin = Field(
        description="`model`: as delivered; `analyst_edited`: the analyst rewrote a delivered "
        "sentence; `analyst_added`: the analyst wrote it where nothing was delivered."
    )
    claim_id: str | None = Field(
        None,
        description="The claim of this report the sentence is; null for delivered text that "
        "was no claim (a key judgment's wording, the scope note, a source line).",
    )
    parent_claim_id: str | None = Field(
        None,
        description="The delivered report's claim the sentence is (`model`), or the one it "
        "stands for when rewritten (`analyst_edited`) or checked again (a `model` sentence with a "
        "new claim, left where that claim's text changed); null when it stands for none, or for "
        "one of several its paragraph listed.",
    )


class RemovedClaim(BaseModel):
    """A claim of the delivered report the edited report no longer has (CRL-168)."""

    claim_id: str = Field(description="The claim's id in the delivered report.")
    text: str
    key_judgment: bool = Field(
        description="A key judgment of the delivered report rested on the claim: flagged, "
        "since the judgment lost part of its support."
    )


class ReportEdits(BaseModel):
    """How a report the analyst edited after delivery differs from the delivered one (CRL-168):
    each sentence's origin, the claims removed, and the counts the review screen shows. Only
    the edited and added sentences, and delivered ones left standing for a claim that is gone,
    were audited; every claim carried over kept its evidence, quotes and review mark."""

    unchanged: int = Field(description="Delivered claims carried over unchanged.")
    edited: int = Field(description="Sentences the analyst rewrote, each now a claim.")
    added: int = Field(description="Sentences the analyst added, each now a claim.")
    removed: int = Field(description="Delivered claims the edited report no longer has.")
    sentences: list[EditedSentence]
    removed_claims: list[RemovedClaim] = Field(default_factory=list)


def _no_edits(edits: "ReportEdits | None") -> bool:
    return edits is None


class FigureCheck(BaseModel):
    """CRL-212: the figures and dates a claim states that its cited evidence does not give
    (`corelata.figures`), on the delivered report's `metadata.figures`."""

    claim_id: str
    # Every unmatched value as the claim writes it, in order.
    unmatched_values: list[str]
    # Those of them the claim works out from two figures of its evidence: worded softly on the
    # Claims tab and never failing a rule.
    derived_values: list[str] = Field(default_factory=list)
    # CRL-326: those of the unmatched values, not derived, that a passage the claim quotes gives
    # outside the quoted words; left out when there are none, so other checks serialise as before.
    unquoted_values: list[str] = Field(default_factory=list, exclude_if=_empty)
    # A `judgment` claim: every value is worded softly and fails no rule.
    judgment: bool = False
    # CRL-221: an `assumption` claim, whose values are its own premise: worded softly and failing
    # no rule, as a judgment's are; left out when false, so other checks serialise as before.
    assumption: bool = Field(False, exclude_if=_unset)


class ReportMetadata(BaseModel):
    run_id: str | None = None
    pack_name: str
    pack_hash: str
    profile: str | None = None
    iteration: int = 0
    status: ReportStatus | None = None
    open_findings: list[str] = Field(default_factory=list)  # Finding ids
    # Stages the report was delivered without (R-M11-2), for example
    # "audit incomplete after 2 attempts: <error>"; any entry makes the status findings_open.
    degradations: list[str] = Field(default_factory=list)
    # CRL-97: the earlier accepted reports the writer read, so `changes_from_previous` can name
    # them in the renders; left out when there are none.
    prior_reports: list[PriorReportRef] = Field(default_factory=list, exclude_if=_empty)
    # CRL-169: how the engine set the handling marking, when the pack orders its markings; left
    # out when the model chose it, so such a report serialises as before.
    marking: MarkingBasis | None = Field(None, exclude_if=_none)
    # CRL-168: a check of a report the analyst edited after delivery; left out otherwise.
    edits: ReportEdits | None = Field(None, exclude_if=_no_edits)
    # CRL-145: the verifier's verdicts on the delivered draft's claims, one per claim that cites a
    # unit, when `roles.verifier` is set; left out when there are none, so a report made without
    # the verifier serialises as it did before.
    verifications: list[ClaimVerification] = Field(default_factory=list, exclude_if=_empty)
    # CRL-212: each claim with a figure or date its cited evidence does not give; left out when
    # there are none, so a report from before the check serialises as it did.
    figures: list[FigureCheck] = Field(default_factory=list, exclude_if=_empty)


class Report(ReportBody):
    metadata: ReportMetadata
