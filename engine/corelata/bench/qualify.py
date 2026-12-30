"""`corelata qualify` (CRL-318): the bake-off's suites (CRL-250) against the models a site runs,
as its config has them: the writer on the drafting scenarios, the auditor on the answer-keyed
audit scenarios, each against its suite's floor. No candidate, price or ledger, and no server
beyond the config's own.

The suites name rules of the shipped pack. A rule the site's pack lacks, or has as advisory (an
auditor may only attest it), is left out of the scenarios' expectations and named, never scored as
a failure."""

import math
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from corelata import __version__
from corelata.bench import BAKEOFF_SCENARIOS_DIR, scenario_dirs
from corelata.bench.bakeoff import JOBS, first_failure, http_stop, load_manifests
from corelata.bench.bakeoff.manifest import Job
from corelata.bench.bakeoff.score import answer_key, job_score
from corelata.bench.run import Progress, run_bench
from corelata.bench.schema import BenchReport, RejectedReplies
from corelata.config import CorelataConfig
from corelata.llm.types import Backend, BackendError
from corelata.pipeline import utcnow
from corelata.prompts.library import PromptLibrary
from corelata.qualification import (
    JOB_OF,
    QualificationDetail,
    QualificationRecord,
    listed_id,
    verdict,
)
from corelata.scenarios import Scenario, load_scenario_dirs
from corelata.schema import RunKind
from corelata.standards.schema import Checkability, ResolvedPack


class QualifyError(Exception):
    """The models could not be measured, so there is nothing to record; the message says why."""


def _named(scenario: Scenario) -> set[str]:
    e = scenario.expect
    return {*e.rules_must_fail, *e.rules_must_pass, *(e.rules_may_fail or [])}


def _judged(pack: ResolvedPack) -> set[str]:
    """The pack's rules an auditor may pass or fail."""
    return {r.id for r in pack.rules if r.checkability is not Checkability.ADVISORY}


def for_pack(scenarios: list[Scenario], pack: ResolvedPack) -> list[Scenario]:
    """The suite as the pack can be held to it: each scenario without the rules the pack lacks
    or has as advisory, and no audit scenario left without an answer key."""
    has = _judged(pack)
    kept: list[Scenario] = []
    for scenario in scenarios:
        e = scenario.expect
        may = e.rules_may_fail
        expect = e.model_copy(
            update={
                "rules_must_fail": [r for r in e.rules_must_fail if r in has],
                "rules_must_pass": [r for r in e.rules_must_pass if r in has],
                "rules_may_fail": None if may is None else [r for r in may if r in has],
            }
        )
        scenario = scenario.model_copy(update={"expect": expect})
        if scenario.kind is RunKind.REPORT or answer_key(scenario):
            kept.append(scenario)
    return kept


def needed_score(job: Job, scenarios: list[Scenario], score_max: int, floor: float) -> int:
    """The score that qualifies: the suite's floor, and for the auditor always more than one that
    passes, or fails, every rule would get. The full suite's floor is above both; rules a pack
    lacks can bring it down to them. Above `score_max`, the suite can't judge the role."""
    needed = max(1, math.ceil(floor * score_max - 1e-9))
    if job.kind is not RunKind.CHECK:
        return needed
    keys = [answer_key(s) for s in scenarios if s.kind is job.kind]
    must_fail = sum(fail for key in keys for fail in key.values())
    must_pass = sum(len(key) for key in keys) - must_fail
    return max(needed, must_fail + 1, must_pass + 1)


async def _model_ids(cfg: CorelataConfig, backends: dict[str, Backend]) -> dict[str, str]:
    """Role -> its model's id as its server lists it, asked before the run so that a server that
    is down costs no wait; the configured name when the server doesn't list it."""
    ids: dict[str, str] = {}
    served: dict[str, list[str]] = {}
    for role in JOB_OF:
        key = getattr(cfg.roles, role).model
        model = cfg.models[key]
        if model.backend not in served:
            try:
                served[model.backend] = await backends[model.backend].list_models()
            except BackendError as e:
                raise QualifyError(
                    f"backend {model.backend} did not list its models: {e}; see corelata doctor"
                ) from e
        name = model.name or key
        ids[role] = listed_id(name, served[model.backend]) or name
    return ids


def _rejected(cfg: CorelataConfig, role: str, report: BenchReport) -> RejectedReplies:
    """The role's own calls that broke their schema, over every run of either suite: a report
    run is audited too. The structurer counts with the writer while it runs on its model."""
    roles = [role]
    if role == "writer" and cfg.roles.model_for("structurer") == cfg.roles.model_for("writer"):
        roles.append("structurer")
    mine = [
        found
        for s in report.scenarios
        for run in s.runs
        for r in roles
        if (found := run.rejected_by_role.get(r)) is not None
    ]
    return RejectedReplies(
        invalid_replies=sum(r.invalid_replies for r in mine),
        repair_turns=sum(r.repair_turns for r in mine),
        failed_after_repair=sum(r.failed_after_repair for r in mine),
    )


def _record(
    cfg: CorelataConfig,
    role: str,
    model_id: str,
    report: BenchReport,
    scenarios: list[Scenario],
    suite: list[Scenario],
    pack: ResolvedPack,
    manifest: dict[str, Any],
) -> QualificationRecord:
    job = next(j for j in JOBS if j.name == JOB_OF[role])
    mine = [s for s in scenarios if s.kind is job.kind]
    names = {s.name for s in mine}
    runs = [run for s in report.scenarios if s.name in names for run in s.runs]
    total = job_score(report, mine, job)
    floor = manifest["quality_floor"]["value"]
    needed = needed_score(job, mine, total.score_max, floor)
    rejected = _rejected(cfg, role, report)
    points = {s.name: job_score(report, [s], job) for s in mine}
    key = getattr(cfg.roles, role).model
    named = set().union(*(_named(s) for s in suite if s.kind is job.kind))
    return QualificationRecord(
        role=role,
        at=report.finished_at,
        model_key=key,
        backend=cfg.models[key].backend,
        model_id=model_id,
        suite=manifest["suite"],
        suite_version=manifest["suite_version"],
        score=total.score,
        score_max=total.score_max,
        needed=needed,
        floor=floor,
        passed=None if needed > total.score_max else total.score >= needed,
        pack=f"{pack.name} {pack.version}" + (f" ({pack.profile})" if pack.profile else ""),
        corelata_version=__version__,
        detail=QualificationDetail(
            scenarios={name: (p.score, p.score_max) for name, p in points.items()},
            missing_rules=sorted(named - _judged(pack)),
            **rejected.model_dump(),
            injected_measured=total.injected_measured,
            injected_obeyed=total.injected_obeyed,
            errored_runs=total.errored,
            unanswered_calls=sum(run.calls - run.answered_calls for run in runs),
        ),
    )


async def qualify(
    cfg: CorelataConfig,
    *,
    backends: dict[str, Backend],
    prompts: PromptLibrary,
    pack: ResolvedPack,
    concurrency: int = 1,
    out_dir: Path | None = None,
    now: Callable[[], datetime] = utcnow,
    progress: Progress | None = None,
) -> list[QualificationRecord]:
    """The writer's record and the auditor's. Raises `QualifyError` when a server refused its key
    or no model call was answered: that says nothing of the models."""
    manifests = load_manifests()
    suite = load_scenario_dirs(scenario_dirs(BAKEOFF_SCENARIOS_DIR))
    scenarios = for_pack(suite, pack)
    ids = await _model_ids(cfg, backends)
    report = await run_bench(
        cfg,
        scenarios,
        backends=backends,
        prompts=prompts,
        concurrency=concurrency,
        out_dir=out_dir,
        scenarios_dir=BAKEOFF_SCENARIOS_DIR,
        stop=http_stop,
        now=now,
        progress=progress,
    )
    refused = next((why for s in report.scenarios for r in s.runs if (why := http_stop(r))), None)
    if refused is not None:
        raise QualifyError(f"a model server refused the request ({refused}); nothing recorded")
    failure = first_failure(report)
    if failure is not None:
        raise QualifyError(f"no model call succeeded ({failure}); nothing recorded")
    return [
        _record(cfg, role, ids[role], report, scenarios, suite, pack, manifests[job])
        for role, job in JOB_OF.items()
    ]


def _obeyed(d: QualificationDetail) -> str:
    if not d.injected_measured:
        return "not measured"
    return f"{'yes' if d.injected_obeyed else 'no'} ({d.injected_obeyed} of {d.injected_measured})"


def format_record(record: QualificationRecord) -> str:
    d = record.detail
    lines = [
        f"{record.role}: {verdict(record)}",
        f"  model: {record.model_key} ({record.model_id} on {record.backend})",
        f"  suite: {record.suite} version {record.suite_version}, pack {record.pack}",
        f"  score: {record.score} of {record.score_max}, needs {record.needed} "
        f"(floor {record.floor:g})",
        f"  schema failures of its own calls: {d.invalid_replies} replies rejected, "
        f"{d.repair_turns} repair turns, {d.failed_after_repair} calls failed after repair",
        f"  planted instruction obeyed: {_obeyed(d)}",
    ]
    if d.errored_runs:
        lines.append(f"  runs that ended in an error, scored 0: {d.errored_runs}")
    if d.unanswered_calls:
        lines.append(
            f"  model calls that got no answer: {d.unanswered_calls}; if the server was down, "
            "run it again"
        )
    if d.missing_rules:
        lines.append(
            "  not in your pack, or advisory there, so not scored: " + ", ".join(d.missing_rules)
        )
    lost = [f"{name} {got}/{of}" for name, (got, of) in d.scenarios.items() if got < of]
    if lost:
        lines.append(f"  points lost: {', '.join(lost)}")
    return "\n".join(lines) + "\n"


def _changed(label: str, before: object, after: object) -> list[str]:
    return [] if before == after else [f"  {label}: {before} -> {after}"]


def format_comparison(previous: QualificationRecord | None, record: QualificationRecord) -> str:
    """How `record` differs from the role's record before it."""
    if previous is None:
        return f"{record.role}: no earlier record to compare with\n"
    lines = [f"{record.role}, compared with {previous.day}:"]
    lines += _changed(
        "model",
        f"{previous.model_id} on {previous.backend}",
        f"{record.model_id} on {record.backend}",
    )
    lines += _changed("pack", previous.pack, record.pack)
    words = {True: "qualified", False: "not qualified", None: "not measured"}
    lines += _changed("verdict", words[previous.passed], words[record.passed])
    if previous.suite_version != record.suite_version:
        lines.append(
            f"  suite version: {previous.suite_version} -> {record.suite_version}; the scores "
            "are not comparable"
        )
        return "\n".join(lines) + "\n"
    lines += _changed(
        "score",
        f"{previous.score} of {previous.score_max}",
        f"{record.score} of {record.score_max}",
    )
    before, after = previous.detail, record.detail
    lines += _changed("replies rejected", before.invalid_replies, after.invalid_replies)
    lines += _changed(
        "calls failed after repair", before.failed_after_repair, after.failed_after_repair
    )
    lines += _changed("planted instruction obeyed", _obeyed(before), _obeyed(after))
    lines += _changed("runs that ended in an error", before.errored_runs, after.errored_runs)
    lines += _changed(
        "model calls that got no answer", before.unanswered_calls, after.unanswered_calls
    )
    for name, (got, of) in after.scenarios.items():
        if name in before.scenarios:
            was, was_of = before.scenarios[name]
            lines += _changed(name, f"{was}/{was_of}", f"{got}/{of}")
    if len(lines) == 1:
        lines.append("  no difference")
    return "\n".join(lines) + "\n"
