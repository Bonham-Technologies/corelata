"""What every stage needs, and the payload helpers they share (spec §7.4)."""

import math
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from corelata.config import CorelataConfig, EvidenceQuotes
from corelata.figures import figure_checks, figure_problems
from corelata.ingest.base import HINT_KEYS
from corelata.ingest.injection import suspect_flag
from corelata.ingest.units import UnitIndex
from corelata.llm.agent import AgentRunner
from corelata.overlap import OVERLAP_RULE, OverlapFinding, overlap_problems, unenforced_line
from corelata.processing import model_provenance
from corelata.quotes import QuoteCheck
from corelata.schema import (
    ClaimVerification,
    Digest,
    FigureCheck,
    Finding,
    MarkingBasis,
    PriorReport,
    ReportBody,
    Source,
    SourceUnit,
    reliability_tier,
)
from corelata.schema.overlap import SourceOverlap
from corelata.schema.ranking import RankedUnit
from corelata.stages.digest_store import DigestStore, SummaryKey
from corelata.standards.schema import FigureCheckMode, OverlapCheckMode, ResolvedPack

if TYPE_CHECKING:  # stages.rank needs this module's estimate_tokens
    from corelata.stages.rank import Ranking


class StageError(Exception):
    def __init__(self, stage: str, message: str) -> None:
        super().__init__(f"{stage}: {message}")
        self.stage = stage


@dataclass(frozen=True)
class ReturnedReport:
    """The report a return's rerun revises (CRL-169): its run id and handling marking, each None
    when no longer recorded (the run, or its report, is gone). The rerun's writer reads each
    disputed claim's text from it verbatim (CRL-139), so its marking counts toward the banner."""

    run_id: str | None
    handling_marking: str | None


def ocr_flag(unit: SourceUnit) -> dict[str, Any]:
    """`{"ocr": true, "ocr_confidence": 0-100}` for a unit OCR read from a scanned page (CRL-95),
    so the writer and the auditor can weigh it (icd203.tc.1); nothing for any other unit."""
    if not unit.meta.get("ocr"):
        return {}
    return {"ocr": True, "ocr_confidence": unit.meta.get("ocr_confidence")}


def unit_flags(unit: SourceUnit) -> dict[str, Any]:
    """What a model's input says about a unit beyond its text: the OCR flag (CRL-95) and
    `"suspect": true` for text that reads as an instruction to an AI system (CRL-137)."""
    return ocr_flag(unit) | suspect_flag(unit.meta)


def estimate_tokens(text: str, bytes_per_token: float) -> int:
    return math.ceil(len(text.encode("utf-8")) / bytes_per_token)


@dataclass
class StageContext:
    cfg: CorelataConfig
    runner: AgentRunner
    pack: ResolvedPack
    sources: list[Source]
    index: UnitIndex
    value_statement: str
    digests: dict[str, Digest] = field(default_factory=dict)
    # sources under the threshold digested only so the writer's budget holds (spec §7.4); the
    # gate still reads their full text
    forced_digests: set[str] = field(default_factory=set)
    # CRL-338: where the host keeps summaries between runs; None sends every digest request. And
    # the stored summaries of an earlier run this one has read.
    digest_store: DigestStore | None = None
    reused_summaries: set[SummaryKey] = field(default_factory=set)
    extra_guidance: str = ""
    gate_evidence: list[str] = field(default_factory=list)
    # Units of non-digested sources the writer's last request left out for the budget (spec
    # §7.4 safety cut); empty whenever every non-digested source fits, as ingest ensures.
    withheld_refs: list[str] = field(default_factory=list)
    # CRL-97: the project's earlier accepted reports the writer and the auditor read, newest
    # first (none cut); empty when the run read none.
    prior_reports: list[PriorReport] = field(default_factory=list)
    # Rules the engine records `not_applicable` (initial coverage) after the audit: the rules
    # with `with_prior_reports` when the project has no earlier accepted report.
    initial_coverage: list[str] = field(default_factory=list)
    # CRL-138: the source entry values the engine wrote over in the last writer or conveyor
    # reply because the analyst stated them (`stages.stated.apply_stated`); empty when none.
    stated_overrides: list[dict[str, Any]] = field(default_factory=list)
    # CRL-169: how the engine set the last writer or conveyor reply's handling marking from the
    # sources' stated markings (`stages.marking`); None when the model chooses it.
    marking: MarkingBasis | None = None
    # CRL-139: the claims of the returned report the reviewer disputed, one finding each; the
    # writer reads them with its first draft. Empty for every run that is not such a rerun.
    reviewer_findings: list[Finding] = field(default_factory=list)
    # CRL-169: on such a rerun, the report it revises, whose marking the banner counts; None for
    # every other run.
    returned: ReturnedReport | None = None
    # CRL-145: the verifier's verdicts on the draft about to be audited (`stages.verify`); empty
    # without `roles.verifier`, and when the verifier did not complete for this draft.
    verifications: list[ClaimVerification] = field(default_factory=list)
    # CRL-171: every unit's score from `roles.ranker` (or the lexical weighting it fell back to);
    # None without a ranker, and the gate orders units by lexical overlap as before.
    ranking: "Ranking | None" = None
    # CRL-171: with a ranking, the units the gate's last request read in full, and those of
    # digested sources the writer's last request read in full beside their digests.
    gate_ranked: list[RankedUnit] = field(default_factory=list)
    writer_ranked: list[RankedUnit] = field(default_factory=list)
    # CRL-213: every unit whose full text went to a model that answered: the gate, the writer,
    # the auditor and the verifier add a request's units only once its call returns, so a request
    # a model refused (a context overflow, then a smaller re-cut) reads nothing.
    read_refs: set[str] = field(default_factory=set)
    # CRL-220: the sources the writer's last answered request had as digests, not in full. A
    # later overflow can digest more (halved budgets, then a re-digest) without the delivered
    # draft's writer ever having read those summaries; coverage's `why` and the quote check
    # (CRL-264) go by this. None until a writer answers, as on every check run.
    writer_digested: set[str] | None = None
    # CRL-277: which of the run's sources repeat each other's passages (`corelata.overlap`); None
    # for a run with one source and for a check run, which gets no overlap finding. A check of an
    # edited report (CRL-168) takes the delivered run's, as recorded there.
    overlap: SourceOverlap | None = None
    # CRL-278: the run checks a report Corelata did not deliver, so the pack's processing check
    # does not apply (`processing_sources`).
    outside_report: bool = False

    def source(self, source_id: str) -> Source:
        return next(s for s in self.sources if s.id == source_id)

    def model_key(self, role: str) -> str:
        return self.cfg.roles.model_for(role)

    def bytes_per_token(self, role: str) -> float:
        return self.cfg.models[self.model_key(role)].bytes_per_token

    def unit_payload(self, refs: list[str]) -> list[dict[str, Any]]:
        out = []
        for ref in refs:
            source, unit = self.index.get(ref)
            out.append(
                {"ref": ref, "text": unit.text, "locator": unit.locator, "source": source.name}
                | unit_flags(unit)
            )
        return out

    def drafted_digests(self) -> set[str]:
        """The sources the delivered draft's writer had only as digests (`writer_digested`); on a
        run no writer has answered (a check run), those digested now (CRL-264)."""
        return set(self.digests) if self.writer_digested is None else self.writer_digested

    def digest_payload(self) -> list[dict[str, Any]]:
        # never where a summary came from (CRL-338): no model is told
        return [d.model_dump(exclude={"reused"}) for d in self.digests.values()]

    def source_payload(self) -> list[dict[str, Any]]:
        """Each source as the writer reads it; a Coglossa export with scored spans adds its
        `reliability_tier` (CRL-96). Ingest's date and origin hints (`HINT_KEYS`) are offered
        only when the pack asks for source details, so without them the payload is the one
        sent before CRL-96. What ingest records for the processing statement never is."""
        out = []
        for s in self.sources:
            provenance = model_provenance(s)
            if not self.pack.source_details:
                provenance = {k: v for k, v in provenance.items() if k not in HINT_KEYS}
            item = {"id": s.id, "name": s.name, "format": s.format, "provenance": provenance}
            tier = reliability_tier(s)
            if tier is not None:
                item["reliability_tier"] = tier
            out.append(item)
        return out

    def processing_sources(self) -> list[Source] | None:
        """The sources the pack's processing check reads (CRL-278): the run's, those of the
        delivered run in a check of its edited report. None in a check of any other report,
        whose sources state nothing, as with their markings (CRL-169)."""
        return None if self.outside_report else self.sources

    @property
    def evidence_quotes(self) -> EvidenceQuotes:
        return self.cfg.pipeline.evidence_quotes

    def quote_check(self) -> QuoteCheck | None:
        """The engine's quote check for this run (CRL-93); None with `evidence_quotes: off`."""
        if self.evidence_quotes is EvidenceQuotes.OFF:
            return None
        ranked = {u.ref for u in self.writer_ranked}
        digested = self.drafted_digests()
        return QuoteCheck(
            required=self.evidence_quotes is EvidenceQuotes.REQUIRED,
            threshold=self.cfg.pipeline.quote_match_threshold,
            unit_text=lambda ref: self.index.text(ref) if self.index.has(ref) else None,
            # the writer sees a digested source's summary, never its units' words, except the
            # units the ranker gave it in full (CRL-171); digested as that writer had them, not
            # as a later overflow's re-digest left them (CRL-264)
            needs_quote=lambda ref: (
                self.index.has(ref) and (self.index.get(ref)[0].id not in digested or ref in ranked)
            ),
        )

    def figure_checks(self, draft: ReportBody) -> list[FigureCheck]:
        """The draft's claims with figures or dates their cited evidence does not give
        (CRL-212); the delivered report records them whatever the profile says."""
        return figure_checks(draft, self.index)

    def figure_problems(self, draft: ReportBody) -> dict[str, list[str]]:
        """The engine's `icd203.tc.8` problems for those figures (CRL-212): none unless the
        profile says `figure_check: fail`."""
        if self.pack.figure_check is not FigureCheckMode.FAIL:
            return {}
        return figure_problems(self.figure_checks(draft))

    def overlap_payload(self) -> dict[str, Any]:
        """The gate's, writer's and auditor's `source_overlap` (CRL-277): the overlap groups,
        each with its overlapping pairs; absent when no sources overlap, so that payload is
        unchanged."""
        if self.overlap is None or not self.overlap.groups:
            return {}
        return {"source_overlap": self.overlap.payload()}

    def overlap_problems(self, draft: ReportBody) -> OverlapFinding | None:
        """The engine's `icd206.src.1` problems for key judgments at high confidence resting on
        one overlap group (CRL-277): none under the profile's `overlap_check: off`, on a pack
        without the rule, and when the draft has none."""
        mode = self.pack.overlap_check
        if self.overlap is None or mode is OverlapCheckMode.OFF:
            return None
        if OVERLAP_RULE not in self.pack.rule_ids():
            return None
        found = overlap_problems(self.overlap, draft)
        if not found.problems:
            return None
        return OverlapFinding(found, minor=mode is OverlapCheckMode.WARN)

    def overlap_unenforced(self, draft: ReportBody) -> list[str]:
        """The degradation line for the delivered draft when the profile says `overlap_check:
        fail` and the pack has no `icd206.src.1` to fail (CRL-277): it names the key judgments
        the check would have failed; none when there are none."""
        mode = self.pack.overlap_check
        if self.overlap is None or mode is not OverlapCheckMode.FAIL:
            return []
        if OVERLAP_RULE in self.pack.rule_ids():
            return []
        found = overlap_problems(self.overlap, draft)
        return [unenforced_line(found)] if found.problems else []

    def check_refs(self, refs: list[str]) -> list[str]:
        """Validation errors for refs that are not in the index (used by every validator),
        worded as an instruction with real refs to copy (R-M11-3)."""
        bad = [r for r in refs if not self.index.has(r)]
        if not bad:
            return []
        examples = ", ".join(self.index.refs()[:3]) or "<source_id>/<unit_id>"
        return [
            f"'{r}' is not a unit id; cite unit ids exactly as given in the input, "
            f"such as {examples}"
            for r in bad
        ]
