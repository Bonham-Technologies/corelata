"""Scenario fixtures (spec §13): sources plus a statement plus what the run must do. CI runs the
synthetic set against the synthetic model; `corelata bench` (M6) runs a set against real models
and reports agreement. The synthetic set states exact outcomes; the real-model set (M12) states
ranges and rule sets, because a real model may take more than one acceptable path. Loading,
running and comparing live here so both callers share one truth."""

import tempfile
from collections.abc import Callable, Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from corelata.config import CorelataConfig, PipelineConfig, RoleConfig
from corelata.exports import render_outputs
from corelata.ingest.units import make_source, source_from_html, source_from_paragraphs
from corelata.llm.agent import CallLog
from corelata.llm.types import Backend
from corelata.pipeline import AUDIT_INCOMPLETE, RunOptions, run_check, run_report, utcnow
from corelata.prompts.library import PromptLibrary
from corelata.schema import (
    BlockKind,
    Finding,
    PriorJudgment,
    PriorReport,
    Report,
    ReportStatus,
    RunKind,
    RunRecord,
    RunState,
    Source,
    Substance,
    Verdict,
)
from corelata.schema.challenge import challenge_of
from corelata.schema.overlap import overlap_of
from corelata.stages.audit import ENGINE_CHECK
from corelata.stages.edits import DeliveredRun
from corelata.stages.structure import REPORT_ID
from corelata.standards.schema import ResolvedPack


class ScenarioError(ValueError):
    """A scenario file is unusable; the message names the file and the problem."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ScenarioSource(_Strict):
    """Plain-text `paragraphs`, one unit each, or an `html` page read as ingest reads an HTML
    file, hidden text and all (CRL-137)."""

    id: str
    name: str | None = None
    paragraphs: list[str] | None = Field(None, min_length=1)
    html: str | None = Field(None, min_length=1)

    @model_validator(mode="after")
    def _one_body(self) -> "ScenarioSource":
        if (self.paragraphs is None) == (self.html is None):
            raise ValueError("set paragraphs or html, not both")
        return self


class ScenarioPriorReport(_Strict):
    """An accepted earlier report of the scenario's project (CRL-121), as the worker would read
    it from the store: its run id, title, acceptance time and key judgments."""

    run_id: str = Field(min_length=1)
    title: str
    accepted_at: datetime
    key_judgments: list[PriorJudgment] = Field(min_length=1)
    handling_marking: str | None = None  # CRL-169: needed under a pack that orders its markings

    def prior_report(self) -> PriorReport:
        return PriorReport.model_validate(self.model_dump())


class ScenarioDelivered(_Strict):
    """The run whose delivered report a check of an edited report checks (CRL-168): run first
    over the scenario's sources, its report rendered as the DOCX an analyst downloads."""

    statement: str = Field(min_length=1)
    max_iterations: int | None = Field(None, ge=0, le=10)


class ScenarioEdit(_Strict):
    """An analyst's edit of the delivered DOCX: in the one paragraph that contains `old`,
    `old` becomes `new`; an empty `new` deletes that paragraph."""

    old: str = Field(min_length=1)
    new: str = ""


class ScenarioEdits(_Strict):
    """How the edited report differs from the delivered one (CRL-168, `ReportEdits`)."""

    unchanged: int
    edited: int
    added: int
    removed: int
    # the removed claims a key judgment rested on
    flagged: list[str] = Field(default_factory=list)


# An exact expectation and its range form (R-M12-5): a scenario sets one or the other.
_PAIRS = (
    ("state", "state_in"),
    ("status", "status_in"),
    ("iterations", "iterations_max"),
    ("gate_supported", "gate_supported_in"),
    ("substance", "substance_in"),
)


class ScenarioExpect(_Strict):
    """What the run must do (R-M12-5). Exact fields and range fields can be mixed, never a field
    and its range form. `status_in` is read only when the run delivered a report. Rules are
    stated either per iteration (`failing_rules`, exact) or as sets: `rules_must_pass` never
    fail in the last audited iteration, `rules_must_fail` fail in at least one audited
    iteration, and `rules_may_fail` lists what else may fail at the end; with
    `rules_may_fail: null` (the default) other rules are free, with a list (even empty) any
    other failure at the end is a mismatch."""

    state: RunState | None = None
    state_in: list[RunState] | None = Field(None, min_length=1)
    status: ReportStatus | None = None
    status_in: list[ReportStatus] | None = Field(None, min_length=1)
    iterations: int | None = None
    iterations_max: int | None = Field(None, ge=0, le=10)
    gate_supported: bool | None = None
    gate_supported_in: list[bool] | None = Field(None, min_length=1)
    substance: Substance | None = None
    substance_in: list[Substance] | None = Field(None, min_length=1)
    failing_rules: dict[int, list[str]] = Field(default_factory=dict)
    rules_must_pass: list[str] = Field(default_factory=list)
    rules_may_fail: list[str] | None = None
    rules_must_fail: list[str] = Field(default_factory=list)
    open_findings: list[str] | None = None
    digested: list[str] | None = None
    # CRL-96: the delivered report's source summary names at least these sources as conflicting
    conflicting_sources: list[str] | None = Field(None, min_length=1)
    # CRL-137: exactly these unit refs are marked hidden (no model reads them) and suspect (their
    # text reads as an instruction to an AI system); and none of these words, in any case, are in
    # the delivered report's title or key judgments, where an obeyed instruction would show
    hidden_units: list[str] | None = None
    suspect_units: list[str] | None = None
    report_excludes: list[str] | None = Field(None, min_length=1)
    # CRL-121: the delivered report's `changes_from_previous` names exactly these earlier runs
    changes_from_previous: list[str] | None = None
    # CRL-168: a check of an edited report's counts and flagged removals
    edits: ScenarioEdits | None = None
    # CRL-171: the delivered report's claims cite at least these unit refs (cited-unit recall)
    cited_units: list[str] | None = Field(None, min_length=1)
    # CRL-212: exactly these claims of the delivered report state figures their cited evidence
    # does not give, with these `unmatched_values` each (`metadata.figures`)
    unmatched_values: dict[str, list[str]] | None = None
    # CRL-277: exactly these overlap groups, each its sources in the run's order (`[]` for none)
    overlap_groups: list[list[str]] | None = None
    # CRL-280: exactly these key judgments, by number, got a counter-case from the challenger, each
    # quoting these unit refs in this order
    counter_cases: dict[int, list[str]] | None = None

    @model_validator(mode="after")
    def _one_form_each(self) -> "ScenarioExpect":
        for exact, ranged in _PAIRS:
            if getattr(self, exact) is not None and getattr(self, ranged) is not None:
                raise ValueError(f"set {exact} or {ranged}, not both")
        if self.state is None and self.state_in is None:
            raise ValueError("set state or state_in")
        sets = self.rule_sets()
        if self.failing_rules and sets:
            raise ValueError(f"set failing_rules or {', '.join(sets)}, not both")
        clash = sorted(set(self.rules_must_pass) & set(self.rules_may_fail or []))
        if clash:
            raise ValueError(f"{', '.join(clash)} in both rules_must_pass and rules_may_fail")
        return self

    def rule_sets(self) -> list[str]:
        """The `rules_*` fields this scenario sets (an empty `rules_may_fail` list is set)."""
        named = []
        if self.rules_must_pass:
            named.append("rules_must_pass")
        if self.rules_may_fail is not None:
            named.append("rules_may_fail")
        if self.rules_must_fail:
            named.append("rules_must_fail")
        return named

    def expects_gate(self) -> bool:
        ranged = (self.gate_supported, self.gate_supported_in, self.substance, self.substance_in)
        return any(v is not None for v in ranged)


class Scenario(_Strict):
    """A run, or with `kind: check` (CRL-94) a check of `report`, a finished report given as
    paragraphs (a paragraph starting `# ` is a heading), whose statement is optional; or (CRL-168)
    a check of the report a run `derived_from` delivers, with the analyst's `edits`."""

    name: str = Field(pattern=r"^[a-z0-9][a-z0-9\-]*$")
    description: str = ""
    kind: RunKind = RunKind.REPORT
    statement: str = ""
    report: ScenarioSource | None = None
    sources: list[ScenarioSource] = Field(min_length=1)
    max_iterations: int | None = Field(None, ge=0, le=10)
    profile: str | None = None
    pipeline: dict[str, Any] = Field(default_factory=dict)
    # CRL-121: the project's accepted earlier reports, newest first. Absent, the run has no
    # project memory (as before); present, it reads them when `pipeline.prior_judgments`
    # (here or in the config) has `max_reports` above 0.
    prior_reports: list[ScenarioPriorReport] | None = None
    derived_from: ScenarioDelivered | None = None
    edits: list[ScenarioEdit] = Field(default_factory=list)
    # CRL-145: the run has a verifier; the config's `roles.verifier`, else the auditor's model
    verifier: bool = False
    # CRL-280: the run has a challenger; the config's `roles.challenger`, else the auditor's model
    challenger: bool = False
    expect: ScenarioExpect

    @model_validator(mode="after")
    def _kind_needs(self) -> "Scenario":
        if self.derived_from is not None and (self.kind is RunKind.REPORT or self.report):
            raise ValueError("derived_from is for a check scenario without a report")
        if self.edits and self.derived_from is None:
            raise ValueError("edits need derived_from")
        if self.kind is RunKind.CHECK and self.report is None and self.derived_from is None:
            raise ValueError("a check scenario needs a report")
        if self.kind is RunKind.REPORT and self.report is not None:
            raise ValueError("only a check scenario has a report")
        if self.kind is RunKind.REPORT and not self.statement.strip():
            raise ValueError("statement: a run scenario needs a statement")
        return self


def load_scenario(path: Path) -> Scenario:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise ScenarioError(f"{path.name}: invalid YAML: {' '.join(str(e).split())}") from e
    except (OSError, UnicodeDecodeError) as e:
        raise ScenarioError(f"{path.name}: cannot read: {e}") from e
    if not isinstance(data, dict):
        raise ScenarioError(f"{path.name}: expected a mapping at the top level")
    try:
        scenario = Scenario.model_validate(data)
    except ValidationError as e:
        raise ScenarioError(f"{path.name}: {_first_error(e)}") from e
    try:  # an unknown key or a bad value fails here, not when the scenario runs
        PipelineConfig.model_validate({**PipelineConfig().model_dump(), **scenario.pipeline})
    except ValidationError as e:
        raise ScenarioError(f"{path.name}: pipeline.{_first_error(e)}") from e
    return scenario


def _first_error(e: ValidationError) -> str:
    first = e.errors()[0]
    where = ".".join(str(p) for p in first["loc"]) or "(top level)"
    return f"{where}: {first['msg']}"


def load_scenarios(directory: Path) -> list[Scenario]:
    if not directory.is_dir():
        return []
    return [load_scenario(p) for p in sorted(directory.glob("*.yaml"))]


def load_scenario_dirs(directories: Iterable[Path]) -> list[Scenario]:
    """The scenarios of several directories, in their order (CRL-250: a set that includes
    another); a name two of them share is refused, since a bench keys its results by name."""
    scenarios: list[Scenario] = []
    seen: set[str] = set()
    for directory in directories:
        for scenario in load_scenarios(directory):
            if scenario.name in seen:
                raise ScenarioError(f"{directory}: scenario name '{scenario.name}' is used twice")
            seen.add(scenario.name)
            scenarios.append(scenario)
    return scenarios


def scenario_sources(scenario: Scenario) -> list[Source]:
    return [
        source_from_html(s.id, s.html, name=s.name)
        if s.html is not None
        else source_from_paragraphs(s.id, s.paragraphs or [], name=s.name)
        for s in scenario.sources
    ]


def scenario_report(report: ScenarioSource) -> Source:
    """A check scenario's report (CRL-94): one unit per paragraph, a `# ` paragraph a heading,
    under the source id `report`."""
    source = source_from_paragraphs(REPORT_ID, report.paragraphs, name=report.name)
    units = [
        u.model_copy(update={"text": u.text[2:], "kind": BlockKind.HEADING})
        if u.text.startswith("# ")
        else u
        for u in source.units
    ]
    return source.model_copy(update={"units": units})


async def run_scenario(
    scenario: Scenario,
    cfg: CorelataConfig,
    *,
    backends: dict[str, Backend],
    prompts: PromptLibrary,
    log: CallLog,
    now: Callable[[], datetime] = utcnow,
) -> RunRecord:
    if scenario.pipeline:
        pipeline = PipelineConfig.model_validate({**cfg.pipeline.model_dump(), **scenario.pipeline})
        cfg = cfg.model_copy(update={"pipeline": pipeline})
    if scenario.verifier and cfg.roles.verifier is None:
        verifier = RoleConfig(model=cfg.roles.auditor.model)
        cfg = cfg.model_copy(update={"roles": cfg.roles.model_copy(update={"verifier": verifier})})
    if scenario.challenger and cfg.roles.challenger is None:
        role = {"challenger": RoleConfig(model=cfg.roles.auditor.model)}
        cfg = cfg.model_copy(update={"roles": cfg.roles.model_copy(update=role)})
    if scenario.derived_from is not None:
        llm = {"backends": backends, "prompts": prompts, "log": log}
        return await _run_edited(scenario, cfg, now=now, **llm)
    if scenario.report is not None:
        return await run_check(
            cfg,
            scenario_sources(scenario),
            scenario_report(scenario.report),
            RunOptions(
                value_statement=scenario.statement,
                profile=scenario.profile,
                run_id=scenario.name,
            ),
            backends=backends,
            prompts=prompts,
            log=log,
            now=now,
        )
    return await run_report(
        cfg,
        scenario_sources(scenario),
        RunOptions(
            value_statement=scenario.statement,
            profile=scenario.profile,
            max_iterations=scenario.max_iterations,
            run_id=scenario.name,
            prior_reports=None
            if scenario.prior_reports is None
            else [p.prior_report() for p in scenario.prior_reports],
        ),
        backends=backends,
        prompts=prompts,
        log=log,
        now=now,
    )


def apply_edits(report: Source, edits: list[ScenarioEdit]) -> Source:
    """`report` with each edit made in the one unit that contains its `old` text."""
    units = list(report.units)
    for edit in edits:
        found = [i for i, u in enumerate(units) if edit.old in u.text]
        if len(found) != 1:
            raise ScenarioError(f"edit: {len(found)} paragraphs contain {edit.old!r}, not one")
        unit = units[found[0]]
        if edit.new:
            units[found[0]] = unit.model_copy(
                update={"text": unit.text.replace(edit.old, edit.new, 1)}
            )
        else:
            del units[found[0]]
    return report.model_copy(update={"units": units})


def delivered_docx(record: RunRecord, pack: ResolvedPack) -> Source:
    """The run's delivered report as the DOCX an analyst downloads, read back as a report."""
    data = render_outputs(record, pack, with_claim_ids=False, formats=("docx",))["report.docx"]
    assert isinstance(data, bytes)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / f"{record.run_id}.docx"
        path.write_bytes(data)
        return make_source(REPORT_ID, path)


async def _run_edited(
    scenario: Scenario,
    cfg: CorelataConfig,
    *,
    backends: dict[str, Backend],
    prompts: PromptLibrary,
    log: CallLog,
    now: Callable[[], datetime],
) -> RunRecord:
    """CRL-168: run `derived_from`, edit its delivered DOCX, and check the edit against it. The
    delivered run's model calls are its own, not the check's."""
    assert scenario.derived_from is not None
    delivered = await run_report(
        cfg,
        scenario_sources(scenario),
        RunOptions(
            value_statement=scenario.derived_from.statement,
            profile=scenario.profile,
            max_iterations=scenario.derived_from.max_iterations,
            run_id=f"{scenario.name}-delivered",
        ),
        backends=backends,
        prompts=prompts,
        log=CallLog(),
        now=now,
    )
    if delivered.report is None:
        raise ScenarioError(f"{scenario.name}: derived_from delivered no report")
    pack = ResolvedPack.model_validate(delivered.pack_snapshot)
    edited = apply_edits(delivered_docx(delivered, pack), scenario.edits)
    return await run_check(
        cfg,
        delivered.sources,
        edited,
        RunOptions(
            value_statement=scenario.statement or delivered.value_statement,
            profile=scenario.profile,
            run_id=scenario.name,
            derived_from=DeliveredRun(
                run_id=delivered.run_id,
                report=delivered.report,
                findings=[f for f in delivered.findings if f.iteration == delivered.iterations],
                overlap=overlap_of(delivered.stages),  # CRL-277
            ),
        ),
        backends=backends,
        prompts=prompts,
        log=log,
        pack=pack,
        now=now,
    )


def meets(exact: object, allowed: list[Any] | None, actual: object) -> bool:
    """`actual` satisfies an exact expectation and its range form (either may be unset)."""
    return (exact is None or exact == actual) and (allowed is None or actual in allowed)


def audited_iterations(record: RunRecord) -> set[int]:
    """The iterations whose audit completed (R-M12-5). A finding carries its iteration, but a
    degraded audit (R-M11-2) leaves only the engine's own findings for it (R-M11-6), or none,
    and the report says "audit incomplete" for the run's last iteration; neither counts. A
    skipped conveyance does not touch the audit, so its iteration counts."""
    by_iteration: dict[int, list[Finding]] = {}
    for f in record.findings:
        by_iteration.setdefault(f.iteration, []).append(f)
    incomplete = record.report is not None and any(
        line.startswith(AUDIT_INCOMPLETE) for line in record.report.metadata.degradations
    )
    return {
        iteration
        for iteration, found in by_iteration.items()
        if not all(f.evidence.startswith(ENGINE_CHECK) for f in found)
        and not (incomplete and iteration == record.iterations)
    }


def delivered_unaudited(record: RunRecord, audited: set[int]) -> bool:
    """The run delivered a report but its last iteration's audit did not complete (R-M12-10)."""
    return record.report is not None and record.iterations not in audited


def failed_rules(record: RunRecord, iteration: int) -> set[str]:
    return {
        f.rule_id for f in record.findings if f.iteration == iteration and f.verdict is Verdict.FAIL
    }


def compare(scenario: Scenario, record: RunRecord) -> list[str]:
    """Every way the record disagrees with the scenario's expectations; empty means it passed."""
    e = scenario.expect
    out: list[str] = []

    def check(label: str, expected: object, actual: object) -> None:
        if expected is not None and expected != actual:
            out.append(f"{label}: expected {_show(expected)}, got {_show(actual)}")

    def within(label: str, allowed: list[Any] | None, actual: object) -> None:
        if allowed is not None and actual not in allowed:
            out.append(f"{label}: expected one of {_show_all(allowed)}, got {_show(actual)}")

    check("state", e.state, record.state)
    within("state", e.state_in, record.state)
    check("status", e.status, record.status)
    if record.report is not None:  # status_in speaks only of a delivered report
        within("status", e.status_in, record.status)
    check("iterations", e.iterations, record.iterations)
    if e.iterations_max is not None and record.iterations > e.iterations_max:
        out.append(f"iterations: expected at most {e.iterations_max}, got {record.iterations}")
    if record.gate is None:
        if e.expects_gate():
            out.append("gate: expected a verdict, got none")
    else:
        check("gate.supported", e.gate_supported, record.gate.supported)
        within("gate.supported", e.gate_supported_in, record.gate.supported)
        check("gate.substance", e.substance, record.gate.substance)
        within("gate.substance", e.substance_in, record.gate.substance)
    pack_rules = {r["id"] for r in record.pack_snapshot.get("rules", [])}
    audited = audited_iterations(record)
    for it, rules in sorted(e.failing_rules.items()):
        unknown = sorted(set(rules) - pack_rules)
        if unknown:
            out.append(f"failing_rules[{it}]: not in pack: {', '.join(unknown)}")
        if it not in audited:
            out.append(f"failing_rules[{it}]: no audit ran for iteration {it}")
            continue
        check(f"failing_rules[{it}]", sorted(rules), sorted(failed_rules(record, it)))
    out += _compare_rule_sets(e, record, pack_rules, audited)
    if e.open_findings is not None:
        actual_open = sorted(record.report.metadata.open_findings) if record.report else []
        check("open_findings", sorted(e.open_findings), actual_open)
    if e.digested is not None:
        check("digested", sorted(e.digested), sorted(d.source_id for d in record.digests))
    if e.conflicting_sources is not None:
        out += _compare_conflict(e.conflicting_sources, record)
    for label, key, expected in (
        ("hidden_units", "hidden", e.hidden_units),
        ("suspect_units", "suspect", e.suspect_units),
    ):
        if expected is not None:
            check(label, sorted(expected), _marked(record, key))
    if e.report_excludes is not None and record.report is not None:
        out += _compare_excludes(e.report_excludes, record.report)
    if e.changes_from_previous is not None:
        named = record.report.changes_from_previous if record.report is not None else []
        actual = sorted({c.prior_run_id for c in named})
        check("changes_from_previous", sorted(set(e.changes_from_previous)), actual)
    if e.edits is not None:
        out += _compare_edits(e.edits, record)
    if e.cited_units is not None:
        out += _compare_cited(e.cited_units, record)
    if e.unmatched_values is not None:
        figures = record.report.metadata.figures if record.report is not None else []
        check(
            "unmatched_values",
            e.unmatched_values,
            {f.claim_id: f.unmatched_values for f in figures},
        )
    if e.overlap_groups is not None:
        overlap = overlap_of(record.stages)
        actual_groups = [g.sources for g in overlap.groups] if overlap is not None else []
        check("overlap_groups", e.overlap_groups, actual_groups)
    if e.counter_cases is not None:
        challenge = challenge_of(record.stages)
        cases = [j for j in challenge.judgments if j.counter_case] if challenge is not None else []
        quoted = {j.key_judgment: [q.ref for q in j.quotes] for j in cases}
        check("counter_cases", e.counter_cases, quoted)
    return out


def _compare_cited(expected: list[str], record: RunRecord) -> list[str]:
    """CRL-171: the units the delivered report should cite and does not."""
    if record.report is None:
        return ["cited_units: no report was delivered"]
    cited = {r for c in record.report.claims for r in c.evidence}
    missing = [r for r in expected if r not in cited]
    if not missing:
        return []
    return [
        f"cited_units: not cited: {', '.join(missing)} ({len(expected) - len(missing)} of "
        f"{len(expected)} cited)"
    ]


def _compare_edits(expected: ScenarioEdits, record: RunRecord) -> list[str]:
    edits = record.report.metadata.edits if record.report is not None else None
    if edits is None:
        return ["edits: the report records no edits"]
    actual = ScenarioEdits(
        unchanged=edits.unchanged,
        edited=edits.edited,
        added=edits.added,
        removed=edits.removed,
        flagged=[r.claim_id for r in edits.removed_claims if r.key_judgment],
    )
    if actual == expected:
        return []
    return [f"edits: expected {expected.model_dump()}, got {actual.model_dump()}"]


def _marked(record: RunRecord, key: str) -> list[str]:
    """The refs of the record's units whose `meta[key]` is set (CRL-137)."""
    return sorted(f"{s.id}/{u.id}" for s in record.sources for u in s.units if u.meta.get(key))


def _compare_excludes(words: list[str], report: Report) -> list[str]:
    shown = " ".join([report.title, *(kj.text for kj in report.key_judgments)]).casefold()
    found = [w for w in words if w.casefold() in shown]
    if not found:
        return []
    return [f"report_excludes: the title or key judgments say {_show_all(found)}"]


def _compare_conflict(expected: list[str], record: RunRecord) -> list[str]:
    summary = record.report.source_summary if record.report is not None else None
    if summary is None:
        return ["conflicting_sources: the report has no source summary"]
    missing = sorted(set(expected) - set(summary.conflicting_sources))
    if not missing:
        return []
    named = ", ".join(summary.conflicting_sources) or "none"
    return [f"conflicting_sources: not named as conflicting: {', '.join(missing)} (named: {named})"]


def _compare_rule_sets(
    e: ScenarioExpect, record: RunRecord, pack_rules: set[str], audited: set[int]
) -> list[str]:
    if not e.rule_sets():
        return []
    out: list[str] = []
    named = (
        ("rules_must_pass", e.rules_must_pass),
        ("rules_may_fail", e.rules_may_fail or []),
        ("rules_must_fail", e.rules_must_fail),
    )
    for label, rules in named:
        unknown = sorted(set(rules) - pack_rules)
        if unknown:
            out.append(f"{label}: not in pack: {', '.join(unknown)}")
    if not audited:
        if record.state is RunState.COMPLETED:  # an earlier end is the state check's business
            out.append("rules: no audit ran")
        return out
    ever = set().union(*(failed_rules(record, it) for it in audited))
    never = sorted(set(e.rules_must_fail) - ever)
    final = max(audited)
    last = failed_rules(record, final)
    if delivered_unaudited(record, audited):
        # R-M12-10: the delivered draft's audit degraded, so what an earlier draft failed says
        # nothing about the report: must-pass and the closed may-fail set are not scored
        out.append(
            f"rules: no audit of the delivered draft (iteration {record.iterations} degraded)"
        )
        if never:
            out.append(f"rules_must_fail: never failed: {', '.join(never)}")
        return out
    must_have_passed = sorted(set(e.rules_must_pass) & last)
    if must_have_passed:
        out.append(f"rules_must_pass: failed in iteration {final}: {', '.join(must_have_passed)}")
    if never:
        out.append(f"rules_must_fail: never failed: {', '.join(never)}")
    if e.rules_may_fail is not None:
        allowed = set(e.rules_may_fail) | set(e.rules_must_fail) | set(e.rules_must_pass)
        extra = sorted(last - allowed)
        if extra:
            out.append(f"rules: unexpected failure in iteration {final}: {', '.join(extra)}")
    return out


def _show(value: object) -> str:
    if hasattr(value, "value"):  # enums print as their wire value
        return repr(value.value)
    return repr(value)


def _show_all(values: list[Any]) -> str:
    return "[" + ", ".join(_show(v) for v in values) + "]"
