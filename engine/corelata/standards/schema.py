"""The standards pack data model (spec §6). Everything a customer edits is strict pydantic."""

from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic.dataclasses import dataclass
from pydantic.json_schema import SkipJsonSchema

from corelata.schema.report import Confidence
from corelata.standards.patterns import PatternRefused, check_pattern

RoleName = Literal["gate", "writer", "conveyor", "auditor"]
RULE_ID = r"^[a-z0-9]+(\.[a-z0-9]+)+$"
SOURCE_SUMMARY = "source_summary"  # the template section (CRL-96)
# CRL-147: the template sections that ask for key assumptions with what changes if they are
# wrong, and indicators tied to the judgment they would move. A template without them (every
# template before CRL-147) asks for neither.
ASSUMPTIONS = "assumptions"
INDICATORS = "indicators"
# CRL-149: the template section that asks, for the main judgment and each alternative, which
# claims are consistent with it and which inconsistent. The review screen shows them as the
# hypotheses-by-evidence matrix; the renders do not, so its place in the order is not used.
HYPOTHESES_MATRIX = "hypotheses_matrix"
# The sections only a writer fills in, which a check run's stages never ask for.
WRITER_ONLY = (ASSUMPTIONS, INDICATORS, HYPOTHESES_MATRIX)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Severity(StrEnum):
    BLOCKING = "blocking"
    MAJOR = "major"
    MINOR = "minor"


class Checkability(StrEnum):
    VERIFIABLE = "verifiable"
    ADVISORY = "advisory"


class RouteTo(StrEnum):
    WRITER = "writer"
    CONVEYOR = "conveyor"


class PriorReportsRule(_Strict):
    """How a rule reads when the run has the key judgments of its project's earlier accepted
    reports (CRL-97); `Rule.with_prior_reports`."""

    checkability: Checkability
    evidence_required: str


def _unset(value: object) -> bool:
    return value is None


def _off(value: bool) -> bool:
    return not value


class SectionScope(_Strict):
    """An analysis section, named by its heading (matched ignoring case and spacing)."""

    section: str = Field(min_length=1)


# CRL-217: where an engine check looks: every key judgment, each analysis section with the given
# heading, or the whole report (its title, key judgments, scope note, analysis, alternatives,
# gaps and indicators, and the source summary, assumptions and indicators when it has them).
CheckScope = Literal["key_judgments", "report"] | SectionScope
Term = Annotated[str, Field(min_length=1, pattern=r"\S")]


class _Check(_Strict):
    scope: CheckScope
    # what the finding recommends; each kind has its own wording when it is left out
    fix: str | None = Field(None, exclude_if=_unset)


class ForbiddenTerms(_Check):
    """A sentence in the scope may not use any of `terms` (whole words, ignoring case)."""

    kind: Literal["forbidden_terms"]
    terms: list[Term] = Field(min_length=1)


class RequiredTerms(_Check):
    """Each key judgment, each section with the heading, or the report as a whole uses every
    one of `terms` (whole words, ignoring case)."""

    kind: Literal["required_terms"]
    terms: list[Term] = Field(min_length=1)


class PatternCheck(_Check):
    """A sentence in the scope may not match `pattern`, a bounded, linear-time regular
    expression (`corelata.standards.patterns`)."""

    kind: Literal["pattern"]
    pattern: str
    case_sensitive: bool = Field(False, exclude_if=_off)

    @field_validator("pattern")
    @classmethod
    def _linear(cls, value: str) -> str:
        try:
            check_pattern(value)
        except PatternRefused as e:
            raise ValueError(f"pattern refused: {e}") from e
        return value


class MaxSentenceWords(_Check):
    """No sentence in the scope has more than `max` words."""

    kind: Literal["max_sentence_words"]
    max: int = Field(ge=1)


class SectionRequired(_Check):
    """The analysis has a section with the scope's heading, and it has text."""

    kind: Literal["section_required"]
    scope: SectionScope


class ProcessingStatement(_Strict):
    """Every source read by OCR, transcribed or translated has a processing statement naming the
    tool (CRL-278, `corelata.processing`). It reads the run's sources, not the report, so it has
    no scope."""

    kind: Literal["processing_statement"]
    fix: str | None = Field(None, exclude_if=_unset)


EngineCheck = Annotated[
    ForbiddenTerms
    | RequiredTerms
    | PatternCheck
    | MaxSentenceWords
    | SectionRequired
    | ProcessingStatement,
    Field(discriminator="kind"),
]


# Dataclasses, not models: FastAPI publishes the schema of every model it finds under a response,
# also below a field that is left out of the response's own schema, as `Rule.examples` is.
@dataclass(config=ConfigDict(extra="forbid"), kw_only=True)
class ExamplePassage:
    """A source passage an example's claims cite, by the ref they cite it with."""

    ref: str = Field(pattern=r"^[^/\s]+/[^/\s]+$")  # "src1/u1"
    text: str = Field(min_length=1, pattern=r"\S")


@dataclass(config=ConfigDict(extra="forbid"), kw_only=True)
class RuleExample:
    """A labelled example of a rule (CRL-316): a report excerpt and the verdict the rule should
    get on it. `corelata pack test` sends it to the configured auditor. `report` takes any of
    the report's own fields; `corelata.standards.examples` fills in the rest and checks it."""

    expect: Literal["pass", "fail", "not_applicable"]
    report: dict[str, Any] = Field(min_length=1)
    passages: list[ExamplePassage] = Field(default_factory=list)
    value_statement: str = ""  # what the analyst asked for, for a rule that judges relevance
    note: str = ""  # why the verdict is the right one; for the pack's readers, never sent


class Rule(_Strict):
    id: str = Field(pattern=RULE_ID)
    title: str
    source: str = ""  # where the standard comes from, e.g. "ICD 203 (2015) D.6.e(2)"
    text: str
    severity: Severity
    checkability: Checkability
    applies_to: list[RoleName]
    evidence_required: str
    route_to: RouteTo
    # CRL-97: the rule judges a report against the project's earlier accepted reports. A run
    # given some reads it with these fields; a run whose project has none records it
    # `not_applicable` (initial coverage) without asking the auditor; a run without project
    # memory reads the rule as written above. Left out of every dump when unset, so a pack
    # without it snapshots and hashes as before.
    with_prior_reports: PriorReportsRule | None = Field(None, exclude_if=_unset)
    # CRL-217: an exact check the engine makes on every draft (`corelata.checks`); a failure
    # fails the rule with the rule's severity and route, as the engine's own checks do, whatever
    # the auditor said. Left out of every dump when unset, so a pack without it snapshots and
    # hashes as before; never sent to a model (`model_view`).
    engine_check: EngineCheck | None = Field(None, exclude_if=_unset)
    # CRL-316: only `corelata pack test` reads them. Excluded from every dump, so no snapshot,
    # hash or model input holds them and labelling a rule changes no run; not in the published
    # schema.
    examples: SkipJsonSchema[list[RuleExample]] = Field(default_factory=list, exclude=True)

    @model_validator(mode="after")
    def _check_is_verifiable(self) -> "Rule":
        problem = self.engine_check_problem()
        if problem is not None:
            raise ValueError(problem)
        return self

    def engine_check_problem(self) -> str | None:
        """Why the rule may not carry its engine check: an advisory rule is attested, never
        failed, so a check could not fail it (as written, or as a run with earlier reports reads
        it, `with_prior_reports`). A processing check is for a minor rule alone (CRL-278): only
        the analyst can state what it asks for, so its failure must not send the draft back."""
        if self.engine_check is None:
            return None
        prior = self.with_prior_reports
        if self.checkability is Checkability.ADVISORY or (
            prior is not None and prior.checkability is Checkability.ADVISORY
        ):
            return (
                f"rule '{self.id}' is advisory and cannot carry an engine_check; make it "
                "verifiable or remove the check"
            )
        if self.severity is not Severity.MINOR and isinstance(
            self.engine_check, ProcessingStatement
        ):
            return (
                f"rule '{self.id}' carries a processing_statement check and must be minor: the "
                "writer cannot fix what it finds"
            )
        return None

    def model_view(self) -> dict[str, object]:
        """The rule as the writer and conveyor read it: without its engine check, which only
        the engine reads (CRL-217)."""
        return self.model_dump(exclude={"engine_check"})


class ItemLimits(_Strict):
    min: int = Field(ge=0)
    max: int = Field(ge=1)

    @model_validator(mode="after")
    def _ordered(self) -> "ItemLimits":
        if self.min > self.max:
            raise ValueError("min must not exceed max")
        return self


class Template(_Strict):
    section_order: list[str]
    key_judgments: ItemLimits
    analysis_max_words: int = Field(ge=50)
    alternatives_required_unless_all_high: bool
    gaps_required: bool


def _empty(values: list[str]) -> bool:
    return not values


class LikelihoodTerm(_Strict):
    term: str
    low: int = Field(ge=0, le=100)
    high: int = Field(ge=0, le=100)
    # CRL-173: other words a judgment may use for this band, as the PHIA Probability Yardstick
    # accepts "likely" or "probable" for one band. A claim still records `term`; the wording check
    # (`corelata.wording`) reads a synonym in a judgment's text as `term`. Empty, as in every
    # lexicon before CRL-173, it is left out of every dump, so such a pack hashes as it did.
    synonyms: list[str] = Field(default_factory=list, exclude_if=_empty)


class Lexicon(_Strict):
    likelihood: list[LikelihoodTerm]
    confidence_definitions: dict[Confidence, str]
    source_descriptors: list[str]
    handling_markings: list[str] = Field(min_length=1)
    # CRL-169: `least_to_most_restrictive` declares `handling_markings` ordered, least restrictive
    # first. The writer is then not asked for the report's marking: the engine sets it to the most
    # restrictive marking the analyst stated for the run's sources (and that of each earlier
    # report the writer reads), and every source of a run must have one stated. Unset, as in
    # every lexicon before, the model chooses from the list; it is left out of every dump then,
    # so such a pack hashes as it did.
    handling_markings_order: Literal["least_to_most_restrictive"] | None = Field(
        None, exclude_if=_unset
    )
    # CRL-96: the terms a source entry's `access` takes. A non-empty list asks every source entry
    # for its date of information, origin and access; an empty one (every lexicon before CRL-96)
    # asks for none of them and is left out of every dump, so such a pack hashes as it did.
    source_access: list[str] = Field(default_factory=list, exclude_if=_empty)
    # CRL-136 (ICD 203 D.6.e(2)): the engine's check of a judgment's uncertainty wording
    # (`corelata.wording`). `likelihood_alternates` are the other rows of the ICD 203 table,
    # `unlisted_probability_words` estimative wording on no row, `confidence_phrases` how a
    # confidence level is written in prose. With any of them the engine fails icd203.tc.2 on a
    # judgment that uses an alternate or unlisted word, puts a confidence phrase and a likelihood
    # in one sentence, or does not write its own likelihood term. The engine reads them; the
    # model is not sent them (`model_view`). Empty lists, as in every lexicon before CRL-136, are
    # left out of every dump, so such a pack hashes and runs as it did.
    likelihood_alternates: list[str] = Field(default_factory=list, exclude_if=_empty)
    unlisted_probability_words: list[str] = Field(default_factory=list, exclude_if=_empty)
    confidence_phrases: list[str] = Field(default_factory=list, exclude_if=_empty)

    @model_validator(mode="after")
    def _one_band_each(self) -> "Lexicon":
        # CRL-173: a word that named two bands would leave the band a judgment meant ambiguous.
        # Only a lexicon with synonyms is checked, so every lexicon before them loads as it did.
        if any(t.synonyms for t in self.likelihood):
            seen: set[str] = set()
            for word in (w for t in self.likelihood for w in (t.term, *t.synonyms)):
                key = " ".join(word.casefold().split())
                if key in seen:
                    raise ValueError(
                        f"likelihood: '{key}' is named twice; a term or synonym names one band"
                    )
                seen.add(key)
        return self

    @model_validator(mode="after")
    def _one_place_each(self) -> "Lexicon":
        # an ordered list ranks each marking once; a repeat would leave its rank ambiguous
        if self.orders_markings:
            seen: set[str] = set()
            for marking in self.handling_markings:
                if marking in seen:
                    raise ValueError(
                        f"handling_markings lists '{marking}' twice; an ordered list names each "
                        "marking once"
                    )
                seen.add(marking)
        return self

    def terms(self) -> set[str]:
        return {t.term for t in self.likelihood}

    def band(self, word: str) -> str | None:
        """The likelihood term whose band `word` names, as a term or a synonym (CRL-173), matched
        ignoring case and spacing; None for a word on no band."""
        key = " ".join(word.casefold().split())
        for t in self.likelihood:
            if key in {" ".join(w.casefold().split()) for w in (t.term, *t.synonyms)}:
                return t.term
        return None

    @property
    def orders_markings(self) -> bool:
        """The engine sets the report's handling marking from its sources' (CRL-169)."""
        return self.handling_markings_order is not None

    @property
    def checks_wording(self) -> bool:
        """The engine checks judgments' uncertainty wording (CRL-136)."""
        return any(getattr(self, name) for name in WORDING_LISTS)

    def model_view(self) -> dict[str, object]:
        """The lexicon as the writer and auditor read it: without the wording lists, which only
        the engine reads (CRL-136), or the markings' order (CRL-169). The prompts call the
        lexicon the only terms the model may use, so a list of words to avoid would read as
        permission."""
        return self.model_dump(exclude={*WORDING_LISTS, "handling_markings_order"})


WORDING_LISTS = ("likelihood_alternates", "unlisted_probability_words", "confidence_phrases")


class PackMeta(_Strict):
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9\-]*$")
    version: str
    extends: str | None = None
    description: str = ""


class RuleOverride(_Strict):
    id: str = Field(pattern=RULE_ID)
    severity: Severity | None = None
    checkability: Checkability | None = None
    route_to: RouteTo | None = None
    text: str | None = None
    evidence_required: str | None = None
    # CRL-121: a whole block sets the rule's `with_prior_reports` (replacing the pack's), `false`
    # clears it, absent keeps the pack's. The other fields change the rule as written.
    with_prior_reports: PriorReportsRule | Literal[False] | None = None
    # CRL-217: likewise a whole check sets the rule's `engine_check`, `false` clears it.
    engine_check: EngineCheck | Literal[False] | None = None

    @field_validator("with_prior_reports", mode="before")
    @classmethod
    def _block_or_false(cls, value: object) -> object:
        # `Literal[False]` alone takes 0 (as YAML writes it) as false; only `false` clears
        if isinstance(value, int | float) and value is not False:
            raise ValueError("must be a block (checkability, evidence_required) or false")
        return value

    @field_validator("engine_check", mode="before")
    @classmethod
    def _check_or_false(cls, value: object) -> object:
        if isinstance(value, int | float) and value is not False:
            raise ValueError("must be a check (kind, scope, ...) or false")
        return value


class ProfileRules(_Strict):
    add: list[Rule] = Field(default_factory=list)
    disable: list[str] = Field(default_factory=list)
    override: list[RuleOverride] = Field(default_factory=list)


class TemplateOverride(_Strict):
    key_judgments: ItemLimits | None = None
    analysis_max_words: int | None = Field(None, ge=50)
    # CRL-96: `false` turns off what the pack asks for: the `source_summary` section, or each
    # source entry's date of information, origin and access (the resolved lexicon's
    # `source_access` is emptied). `true` or absent keeps the pack's choice.
    source_summary: bool | None = None
    source_details: bool | None = None


def _english(value: str) -> bool:
    return value == "en"


def _blank(value: str) -> bool:
    return not value


CitationStyle = Literal["default", "ics206-01"]


def _default_style(value: str) -> bool:
    return value == "default"


# A BCP 47 language tag in its common shape: a 2-3 letter language, then subtags ("en", "en-GB",
# "sr-Latn-RS"); the renderers write it as given.
LANGUAGE_TAG = r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{1,8})*$"


class ProfileFormat(_Strict):
    docx_reference: Path | None = None
    heading_style: Literal["plain", "numbered"] = "plain"
    # CRL-139: the renders end with "How this report was produced" (the roles' models, the pack
    # and its hash, the audit result and how many claims a reviewer checked). Off by default and
    # left out of every dump while off, so a pack without it hashes and renders as before.
    production_statement: bool = Field(False, exclude_if=_off)
    # CRL-146: with the production statement on, one more line says how many key judgments the
    # run's likelihood probe flagged (`pipeline.likelihood_probe`). Off by default and left out
    # of every dump while off, so a pack without it hashes and renders as before.
    likelihood_probe: bool = Field(False, exclude_if=_off)
    # CRL-280: the renders end with "Counter-cases to the key judgments", what the run's challenger
    # argued (`roles.challenger`). Off by default and left out of every dump while off, so a pack
    # without it hashes and renders as before.
    challenge_annex: bool = Field(False, exclude_if=_off)
    # CRL-172: the language the HTML, Word and PDF renders declare, and the author and subject
    # properties of the Word and PDF files. Left out of every dump at their defaults ("en", none),
    # so a pack without them hashes and renders as before.
    language: str = Field("en", pattern=LANGUAGE_TAG, exclude_if=_english)
    author: str = Field("", max_length=200, exclude_if=_blank)
    subject: str = Field("", max_length=500, exclude_if=_blank)
    # CRL-278: how the sources section writes each source. `ics206-01` follows the layout of ICS
    # 206-01: elements between pipes, the source descriptor last (`render.outline.source_line`).
    # Left out of every dump at its default, so a pack without it hashes and renders as before.
    citation_style: CitationStyle = Field("default", exclude_if=_default_style)


class ProfileReview(_Strict):
    """How a team reviews its reports (CRL-139)."""

    # Accept is refused until every claim a key judgment rests on is marked checked and no
    # claim of the report is marked disputed.
    require_key_judgments_checked: bool = False


def _no_review_rules(review: ProfileReview) -> bool:
    return review == ProfileReview()


class LexiconAdditions(_Strict):
    handling_markings: list[str] = Field(default_factory=list)
    source_descriptors: list[str] = Field(default_factory=list)


class FigureCheckMode(StrEnum):
    """CRL-212: what the engine does with a figure or date a claim states that its cited
    evidence does not give (`corelata.figures`). `flag` (the default) records it for the
    reviewer; `fail` also fails icd203.tc.8, which sends the draft back to the writer."""

    FLAG = "flag"
    FAIL = "fail"


def _flag(mode: "FigureCheckMode") -> bool:
    return mode is FigureCheckMode.FLAG


class OverlapCheckMode(StrEnum):
    """CRL-277: what the engine does with a key judgment at high confidence whose claims cite
    only sources that repeat each other's passages (`corelata.overlap`). `warn` (the default)
    fails the pack's corroboration rule, icd206.src.1, at minor: the Audit tab shows it and the
    draft is not sent back. `fail` fails the rule at its own severity, which sends the draft back
    to the writer; `off` makes no finding. The overlap is recorded, and the models told of it,
    whatever the setting."""

    OFF = "off"
    WARN = "warn"
    FAIL = "fail"


def _warn(mode: "OverlapCheckMode") -> bool:
    return mode is OverlapCheckMode.WARN


class Profile(_Strict):
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9\-]*$")
    extends: str
    draft: bool = False
    rules: ProfileRules = Field(default_factory=ProfileRules)
    template: TemplateOverride | None = None
    tone: str = ""
    format: ProfileFormat = Field(default_factory=ProfileFormat)
    lexicon: LexiconAdditions = Field(default_factory=LexiconAdditions)
    review: ProfileReview = Field(default_factory=ProfileReview)
    figure_check: FigureCheckMode = FigureCheckMode.FLAG
    overlap_check: OverlapCheckMode = OverlapCheckMode.WARN


class ResolvedPack(BaseModel):
    """What a run snapshots (spec §6.6). Rules are sorted by id so the hash is stable."""

    name: str
    version: str
    profile: str | None
    rules: list[Rule]
    template: Template
    lexicon: Lexicon
    tone: str
    format: ProfileFormat
    # CRL-139: left out of every dump while every setting is off, so a pack without them
    # snapshots and hashes as before.
    review: ProfileReview = Field(default_factory=ProfileReview, exclude_if=_no_review_rules)
    # CRL-212: left out of every dump while `flag`, so a pack without it snapshots and hashes as
    # before (a factory, so the published schema has it optional, as the dump leaves it out)
    figure_check: FigureCheckMode = Field(
        default_factory=lambda: FigureCheckMode.FLAG, exclude_if=_flag
    )
    # CRL-277: left out of every dump while `warn`, so a pack without it snapshots and hashes as
    # before
    overlap_check: OverlapCheckMode = Field(
        default_factory=lambda: OverlapCheckMode.WARN, exclude_if=_warn
    )
    # Where the profile's reference document lives on this machine. Excluded from every dump so
    # the snapshot and pack_hash stay identical across installs (spec §6.6); None when rebuilt
    # from a snapshot. Set by the loader, read by the DOCX renderer; not in the published schema.
    docx_reference_path: SkipJsonSchema[Path | None] = Field(None, exclude=True)

    def rule(self, rule_id: str) -> Rule:
        for r in self.rules:
            if r.id == rule_id:
                return r
        raise KeyError(rule_id)

    def rules_for(self, role: RoleName) -> list[Rule]:
        return [r for r in self.rules if role in r.applies_to]

    def rule_ids(self) -> list[str]:
        return [r.id for r in self.rules]

    @property
    def source_details(self) -> bool:
        """Source entries carry date of information, origin and access (CRL-96)."""
        return bool(self.lexicon.source_access)

    @property
    def source_summary(self) -> bool:
        """The report has a source summary statement (CRL-96)."""
        return SOURCE_SUMMARY in self.template.section_order

    @property
    def assumptions(self) -> bool:
        """The report states its key assumptions with what changes if they are wrong
        (CRL-147)."""
        return ASSUMPTIONS in self.template.section_order

    @property
    def indicators(self) -> bool:
        """The report ties indicators to the judgments they would move (CRL-147)."""
        return INDICATORS in self.template.section_order

    @property
    def hypotheses_matrix(self) -> bool:
        """The writer weighs the main judgment and each alternative against the claims
        (CRL-149)."""
        return HYPOTHESES_MATRIX in self.template.section_order

    def for_check(self) -> "ResolvedPack":
        """The pack as a check run's stages read it (CRL-147, R-CRL147-3): without the
        `assumptions`, `indicators` and `hypotheses_matrix` (CRL-149) sections, which only a
        writer fills in. A check maps a report someone else wrote and never asks for them
        (R-CRL94-4), so the engine does not hold it to them; the auditor still judges
        icd203.tc.3 and tc.4 from its prose. A pack without them is returned as it is."""
        if not (self.assumptions or self.indicators or self.hypotheses_matrix):
            return self
        order = [s for s in self.template.section_order if s not in WRITER_ONLY]
        template = self.template.model_copy(update={"section_order": order})
        return self.model_copy(update={"template": template})

    def prior_report_rules(self) -> list[str]:
        """The ids of the rules with `with_prior_reports` (CRL-97)."""
        return [r.id for r in self.rules if r.with_prior_reports is not None]

    def for_run(self, *, prior_reports: bool) -> "ResolvedPack":
        """The pack as a run's stages read it (CRL-97): a rule with `with_prior_reports` takes
        that block's checkability and evidence when the run has earlier accepted reports to
        read, and stays as written otherwise; the block itself is dropped, so every rule dumps
        as it did before the block existed. A pack without such rules is returned as it is."""
        if not self.prior_report_rules():
            return self
        rules = []
        for r in self.rules:
            if r.with_prior_reports is not None:
                update: dict[str, object] = {"with_prior_reports": None}
                if prior_reports:
                    update |= dict(r.with_prior_reports)
                r = r.model_copy(update=update)
            rules.append(r)
        return self.model_copy(update={"rules": rules})
