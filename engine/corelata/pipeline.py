"""The run: gate → writer → conveyor → auditor with one bounded loop (spec §7). A gate or writer
failure ends the run in `failed` with the error recorded; a conveyor or auditor failure is
recorded as a degradation and the report is still delivered (R-M11-2). Nothing raises."""

import asyncio
import logging
import secrets
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Protocol

from corelata import __version__
from corelata.checks import pattern_cut_lines
from corelata.config import CorelataConfig, config_hash
from corelata.coverage import source_coverage
from corelata.ingest.units import UnitIndex, model_view
from corelata.llm.agent import AGENT_FAILURES, AgentRunner, CallLog
from corelata.llm.prompt_cut import prompt_cut_lines
from corelata.llm.types import OVERSIZE_ERRORS, Backend
from corelata.overlap import cut_line, find_overlap
from corelata.prompts.check import check_prompt_ids, probe_prompt_ids, run_prompt_ids
from corelata.prompts.library import PromptLibrary
from corelata.schema import (
    CheckedReport,
    ClaimVerification,
    DiscoveryResult,
    DraftRecord,
    Finding,
    JudgmentChangeFound,
    PriorReport,
    PriorReportRef,
    Report,
    ReportBody,
    ReportEdits,
    ReportMetadata,
    ReportStatus,
    RunKind,
    RunRecord,
    RunState,
    Source,
    StageResult,
    Substance,
)
from corelata.schema.challenge import CHALLENGE_STAGE
from corelata.schema.coverage import COVERAGE, SourceCoverage
from corelata.schema.overlap import OVERLAP_STAGE
from corelata.schema.probe import PROBE_STAGE
from corelata.schema.progress import ModelWait
from corelata.schema.ranking import RANKING_STAGE, RankedUnit, ranked_output
from corelata.stages.audit import (
    AuditOutcome,
    apply_engine_checks,
    decide_next,
    engine_only_findings,
    merge_engine_findings,
    open_findings,
    run_auditor,
)
from corelata.stages.challenge import run_challenger
from corelata.stages.changes import run_changes
from corelata.stages.context import ReturnedReport, StageContext, StageError
from corelata.stages.convey import run_conveyor
from corelata.stages.digest import gate_overflow, run_digests, writer_overflow
from corelata.stages.digest_store import DigestStore
from corelata.stages.edits import (
    Alignment,
    DeliveredRun,
    Derived,
    align,
    derive,
    merge_findings,
)
from corelata.stages.gate import run_discovery, run_gate
from corelata.stages.marking import apply_marking, run_marking_errors
from corelata.stages.prior import select_prior_reports
from corelata.stages.probe import run_likelihood_probe
from corelata.stages.rank import rank_units
from corelata.stages.structure import REPORT_ID, run_structurer, suspect_claims
from corelata.stages.verify import run_verifier, verifier_problems
from corelata.stages.write import run_writer
from corelata.standards.loader import load_pack, pack_hash
from corelata.standards.schema import ResolvedPack

# The longest degradation line the report carries (R-M11-7).
DEGRADATION_CHARS = 200
# The degradation line for an audit the run was delivered without; `scenarios` reads it.
AUDIT_INCOMPLETE = "audit incomplete"
# The degradation line for a verification the run went on without (CRL-145).
VERIFICATION_INCOMPLETE = "verification incomplete"
# The degradation line for a ranker the run went on without (CRL-171).
RANKER_FALLBACK = "ranker unavailable, passages chosen by lexical weighting"


def utcnow() -> datetime:
    return datetime.now(UTC)


def _short(line: str) -> str:
    """R-M11-7: a degradation line cut to `DEGRADATION_CHARS`, marked with "…" when cut."""
    return line if len(line) <= DEGRADATION_CHARS else line[: DEGRADATION_CHARS - 1] + "…"


@dataclass
class RunOptions:
    value_statement: str
    profile: str | None = None
    max_iterations: int | None = None
    extra_guidance: str = ""
    run_id: str | None = None
    parent_run_id: str | None = None
    created_at: datetime | None = None  # when the run was created, if before this execution
    # CRL-97: the project's newest accepted reports, newest first, as the host found them (the
    # worker reads them for a queued run); None when the host has no project memory (`corelata
    # run`, the bench) or `pipeline.prior_judgments.max_reports` is 0.
    prior_reports: list[PriorReport] | None = None
    # CRL-94: the finished report a check run audits (its source id `report`); None for a run
    # that writes its own report.
    checked_report: Source | None = None
    # CRL-139: a return's disputed claims, one writer finding each, for the rerun's first draft
    reviewer_findings: list[Finding] = field(default_factory=list)
    # CRL-169: the handling marking of the parent run's report, which a return's rerun (one with
    # `reviewer_findings`) counts toward its banner; None when unrecorded (the parent run, or its
    # report, is gone). Ignored for every other run.
    parent_marking: str | None = None
    # CRL-168: with a check, the run whose delivered report `checked_report` is, as the analyst
    # edited it; only the analyst's sentences are mapped and audited.
    derived_from: DeliveredRun | None = None


class RunObserver(Protocol):
    """What a host (the worker) learns while a run executes, and the one question the pipeline
    asks it (spec §7.2 `cancelled`, §10.1 cancel). Hooks run between model calls; they must not
    raise for the run to stay unattended."""

    async def state_changed(self, record: RunRecord) -> None: ...

    async def stage_recorded(self, record: RunRecord, result: StageResult) -> None: ...

    async def cancel_requested(self) -> bool: ...

    async def waiting(self, wait: ModelWait | None) -> bool:
        """The model server the run now waits for (CRL-314), None once it waits for none. Called
        while a stage runs, only with `retry.outage_wait_s` set. False: not shown, ask again."""
        ...


class NullObserver:
    async def state_changed(self, record: RunRecord) -> None:
        return None

    async def stage_recorded(self, record: RunRecord, result: StageResult) -> None:
        return None

    async def cancel_requested(self) -> bool:
        return False

    async def waiting(self, wait: ModelWait | None) -> bool:
        return True


class RunCancelled(Exception):
    """The observer asked for a cancel; caught in execute(), never leaves run_report."""


log = logging.getLogger("corelata.pipeline")

# CRL-148: how often a run with a streamed backend asks its observer, while a stage runs,
# whether it was cancelled
CANCEL_POLL_S = 0.5
CANCELLED_IN_STAGE = "cancelled while it ran"


def load_run_pack(cfg: CorelataConfig, profile: str | None) -> ResolvedPack:
    return load_pack(
        cfg.standards.default_pack,
        packs_dir=cfg.standards.packs_dir,
        profile=profile or cfg.standards.default_profile,
    )


class _Run:
    """One execution; holds the record and the mutable context."""

    def __init__(
        self,
        cfg: CorelataConfig,
        sources: list[Source],
        options: RunOptions,
        *,
        backends: dict[str, Backend],
        prompts: PromptLibrary,
        log: CallLog,
        pack: ResolvedPack,
        now: Callable[[], datetime],
        observer: RunObserver,
        digests: DigestStore | None,
    ) -> None:
        self.now = now
        self.observer = observer
        self.log = log
        self.backends = backends
        # CRL-171: the line the report carries when the ranker failed and the run fell back
        self.ranker_degradation: str | None = None
        # CRL-277: the line it carries when the overlap check compared only the first passages
        self.overlap_degradation: str | None = None
        visible = model_view(sources)  # CRL-137: hidden text stays in the record only
        self.ctx = StageContext(
            cfg=cfg,
            runner=AgentRunner(cfg, backends, prompts, log),
            pack=pack,
            sources=visible,
            index=UnitIndex.from_sources(visible),
            value_statement=options.value_statement.strip(),
            extra_guidance=options.extra_guidance,
            digest_store=digests,
        )
        self.pack = pack
        self.found = options.prior_reports
        self.checked = options.checked_report
        given = self._read_prior_reports()
        self.ctx.reviewer_findings = list(options.reviewer_findings)
        if options.reviewer_findings:
            self.ctx.returned = ReturnedReport(options.parent_run_id, options.parent_marking)
        if given == []:  # project memory, and the project has no accepted report
            self.ctx.initial_coverage = pack.prior_report_rules()
        self.max_iterations = (
            cfg.pipeline.max_iterations
            if options.max_iterations is None
            else options.max_iterations
        )
        self.derived_from = options.derived_from
        self.ctx.outside_report = self.checked is not None and self.derived_from is None
        self.record = RunRecord(
            corelata_version=__version__,
            run_id=options.run_id or secrets.token_hex(6),
            kind=RunKind.REPORT if self.checked is None else RunKind.CHECK,
            checked_report=self.checked,
            derived_from_run_id=self.derived_from.run_id if self.derived_from else None,
            created_at=options.created_at or now(),
            value_statement=self.ctx.value_statement,
            profile=pack.profile,
            parent_run_id=options.parent_run_id,
            extra_guidance=options.extra_guidance,
            pack_name=pack.name,
            pack_hash=pack_hash(pack),
            pack_snapshot=pack.model_dump(mode="json"),
            config_hash=config_hash(cfg),
            prompt_versions=prompts.versions(
                run_prompt_ids(
                    verifier=cfg.roles.verifier is not None,
                    challenger=cfg.roles.challenger is not None,
                )
                + probe_prompt_ids(cfg.pipeline.likelihood_probe.samples)
                if self.checked is None
                else check_prompt_ids()
            ),
            sources=sources,
            prior_reports=given or [],
            max_iterations=self.max_iterations,
            usage=log.usage(),
            reviewer_findings=list(options.reviewer_findings),
        )
        self.halved = False
        # CRL-148: with a streamed backend, a cancel cuts the stage it lands in and closes the
        # connections of its model calls; without one it waits for the stage's end, as before
        self.cuts_on_cancel = any(b.stream for b in cfg.backends.values())
        self.outages = self.ctx.runner.outages  # CRL-314: None with `retry.outage_wait_s` unset
        self.shown_wait: ModelWait | None = None  # what the observer was last told

    def _read_prior_reports(self) -> list[PriorReport] | None:
        """The earlier accepted reports this run is given (CRL-97), newest first, each marked
        `cut` or not by `pipeline.prior_judgments`; None without project memory. The kept ones
        go on the context, and the pack the stages read follows them; a check's is never held to
        the writer's sections (CRL-147), also when an oversize retry reads them again."""
        limits = self.ctx.cfg.pipeline.prior_judgments
        if self.found is None or limits.max_reports == 0:
            given = None
        else:
            given = select_prior_reports(
                self.found,
                max_reports=limits.max_reports,
                budget_tokens=limits.budget_tokens,
                bytes_per_token=self.ctx.bytes_per_token("writer"),
            )
        self.ctx.prior_reports = [r for r in given or [] if not r.cut]
        pack = self.pack.for_run(prior_reports=bool(self.ctx.prior_reports))
        self.ctx.pack = pack if self.checked is None else pack.for_check()
        return given

    def _reads_prior_reports(self) -> bool:
        """The run has project memory, so the writer may receive up to
        `pipeline.prior_judgments.budget_tokens` of earlier judgments (CRL-121)."""
        return self.found is not None and self.ctx.cfg.pipeline.prior_judgments.max_reports > 0

    async def stage[T](
        self,
        state: RunState,
        iteration: int,
        fn: Callable[[], Awaitable[T]],
        output: Callable[[T], dict[str, Any] | None] = lambda r: None,
    ) -> T:
        """Run one stage with the spec §7.5 retry ladder; record every attempt. A cancel the
        observer reports is honoured here, between stages, and with a streamed backend also
        while the stage runs (`_watched`, CRL-148): the stage is recorded as cancelled."""
        if await self.observer.cancel_requested():
            raise RunCancelled
        self.record.state = state
        await self.observer.state_changed(self.record)
        attempts = 0
        while True:
            started = self.now()
            attempts += 1
            try:
                result = await self._watched(fn)
            except RunCancelled:
                await self._record_stage(state, iteration, started, error=CANCELLED_IN_STAGE)
                raise
            except OVERSIZE_ERRORS as e:
                await self._record_stage(state, iteration, started, error=str(e))
                if self.halved:
                    raise
                self.halved = True
                memory = self.ctx.cfg.pipeline.prior_judgments
                self.ctx.cfg = self.ctx.cfg.model_copy(
                    update={
                        "pipeline": self.ctx.cfg.pipeline.model_copy(
                            update={
                                # CRL-121: the earlier judgments are writer input too
                                "prior_judgments": memory.model_copy(
                                    update={"budget_tokens": max(100, memory.budget_tokens // 2)}
                                ),
                                "digest_threshold_tokens": max(
                                    500, self.ctx.cfg.pipeline.digest_threshold_tokens // 2
                                ),
                                "digest_chunk_tokens": max(
                                    500, self.ctx.cfg.pipeline.digest_chunk_tokens // 2
                                ),
                                "writer_unit_budget_tokens": max(
                                    500, self.ctx.cfg.pipeline.writer_unit_budget_tokens // 2
                                ),
                                # CRL-171: the ranked units are writer input too
                                "ranking": self.ctx.cfg.pipeline.ranking.model_copy(
                                    update={
                                        "writer_budget_tokens": (
                                            self.ctx.cfg.pipeline.ranking.writer_budget_tokens // 2
                                        )
                                    }
                                ),
                            }
                        )
                    }
                )
                self.ctx.runner.cfg = self.ctx.cfg
                if not self.record.drafts:
                    # CRL-121: re-cut the earlier reports to the halved budget; once a draft has
                    # been written against them the run keeps them, so its
                    # `changes_from_previous` names only reports the run read
                    self.record.prior_reports = self._read_prior_reports() or []
                try:
                    await self._watched(self._digest)
                except RunCancelled:
                    await self._record_stage(state, iteration, self.now(), error=CANCELLED_IN_STAGE)
                    raise
                except StageError as redigest:
                    await self._record_stage(state, iteration, self.now(), error=str(redigest))
                    raise
                continue
            except StageError as e:
                await self._record_stage(state, iteration, started, error=str(e))
                raise
            except AGENT_FAILURES as e:
                await self._record_stage(state, iteration, started, error=str(e))
                if attempts >= 2:
                    raise
                continue
            await self._record_stage(state, iteration, started, output=output(result))
            return result

    async def _watched[T](self, fn: Callable[[], Awaitable[T]]) -> T:
        """`fn()`, asking the observer every `CANCEL_POLL_S` whether the run was cancelled when
        the run has a streamed backend (CRL-148). A cancel cancels the stage's task, which
        closes the connection of the model call in flight, and raises `RunCancelled`. With
        `retry.outage_wait_s` set (CRL-314) it also tells the observer which model server the
        stage waits for, and a cancel ends such a wait whether or not a backend streams."""
        if not self.cuts_on_cancel and self.outages is None:
            return await fn()
        task = asyncio.ensure_future(fn())
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=CANCEL_POLL_S)
                wait = None if done or self.outages is None else self.outages.current()
                await self._show_wait(wait)
                if done:
                    return task.result()
                if (self.cuts_on_cancel or wait is not None) and await self._polled_cancel():
                    task.cancel()
                    await asyncio.wait({task})
                    if not task.cancelled():  # it ended meanwhile: its outcome is dropped
                        task.exception()
                    raise RunCancelled
        finally:
            if not task.done():  # this run itself is being cancelled (a worker stopping): the
                task.cancel()  # stage's calls close their connections before the run unwinds
                await asyncio.wait({task})
                if not task.cancelled():
                    task.exception()

    async def _show_wait(self, wait: ModelWait | None) -> None:
        """Tell the observer when the server the run waits for changed (CRL-314)."""
        if wait != self.shown_wait and await self.observer.waiting(wait):
            self.shown_wait = wait

    async def _polled_cancel(self) -> bool:
        """The observer's answer to a poll while a stage runs; a poll that fails (the database
        briefly unreachable) reads as not cancelled, so it never cuts a stage. The check before
        each stage and the recording of its result still surface a lasting outage."""
        try:
            return await self.observer.cancel_requested()
        except Exception as e:
            log.warning(
                "run %s: the cancel poll failed, the stage goes on: %s",
                self.record.run_id,
                e,
                extra={"run_id": self.record.run_id},
            )
            return False

    async def _record_stage(
        self,
        state: RunState,
        iteration: int,
        started: datetime,
        *,
        output: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> None:
        result = StageResult(
            stage=state.value,
            iteration=iteration,
            ok=error is None,
            output=output,
            error=error,
            started_at=started,
            finished_at=self.now(),
        )
        self.record.stages.append(result)
        await self.observer.stage_recorded(self.record, result)

    def _overrides(self) -> dict[str, Any]:
        """The stage output's `stated_overrides` (CRL-138): the source entry values the engine
        wrote over with the analyst's; absent when there were none, so the output is unchanged.
        And its `marking` (CRL-169): how the engine set the handling marking, absent when the
        model chose it."""
        found = self.ctx.stated_overrides
        out: dict[str, Any] = {"stated_overrides": list(found)} if found else {}
        if self.ctx.marking is not None:
            out["marking"] = self.ctx.marking.model_dump()
        return out

    def _degradation(self, what: str, state: RunState, iteration: int, error: Exception) -> str:
        """R-M11-2: the line the report carries for a stage it was delivered without, counting
        the attempts `stage()` recorded as failed for that stage and iteration."""
        n = sum(
            1
            for s in self.record.stages
            if s.stage == state.value and s.iteration == iteration and not s.ok
        )
        # R-M11-7: one short line; the full text stays in the failed stage row and the trace
        first = _short(" ".join(str(error).split("; ")[0].split()))
        return f"{what} after {n} attempt{'' if n == 1 else 's'}: {first}"

    async def execute(self) -> RunRecord:
        if self.checked is not None and self.derived_from is not None:
            return await self._execute_edited(self.checked, self.derived_from)
        if self.checked is not None:
            return await self._execute_check(self.checked)
        rec = self.record
        try:
            await self.stage(RunState.INGESTING, 0, self._ingest, lambda d: {"digested": sorted(d)})
            await self._rank()
            await self._overlap()
            verdict = await self.stage(
                RunState.GATING,
                0,
                lambda: run_gate(self.ctx),
                lambda v: v.model_dump() | self._ranked(self.ctx.gate_ranked),
            )
            rec.gate = verdict
            if not verdict.supported or verdict.substance is Substance.INSUFFICIENT:
                rec.state = RunState.GATE_REJECTED
                return self._finish()
            self.ctx.gate_evidence = list(verdict.evidence)
            if verdict.substance is Substance.THIN and verdict.suggested_scope:
                self.ctx.extra_guidance = (
                    f"{self.ctx.extra_guidance}\nThe gate judged the material thin. Scope note "
                    f"must include: {verdict.suggested_scope}"
                ).strip()
            iteration = 0
            prior: ReportBody | None = None
            draft: ReportBody | None = None
            next_stage = "drafting"
            findings: list[Finding] = []
            degradations: list[str] = [
                line for line in (self.ranker_degradation, self.overlap_degradation) if line
            ]
            while True:
                routed = [f for f in open_findings(findings)]
                if next_stage == "drafting":
                    draft = await self.stage(
                        RunState.DRAFTING,
                        iteration,
                        lambda it=iteration, p=prior, r=routed: run_writer(
                            self.ctx,
                            iteration=it,
                            prior=p,
                            findings=[f for f in r if f.route_to == "writer"],
                        ),
                        lambda b: {
                            "title": b.title,
                            "claims": len(b.claims),
                            "withheld_units": len(self.ctx.withheld_refs),
                            **self._overrides(),
                            **self._ranked(self.ctx.writer_ranked),
                        },
                    )
                    rec.drafts.append(DraftRecord(role="writer", iteration=iteration, report=draft))
                assert draft is not None
                try:
                    draft = await self.stage(
                        RunState.CONVEYING,
                        iteration,
                        lambda it=iteration, d=draft, r=routed: run_conveyor(
                            self.ctx,
                            iteration=it,
                            draft=d,
                            findings=[f for f in r if f.route_to == "conveyor"],
                        ),
                        lambda b: {"title": b.title, **self._overrides()},
                    )
                except (*AGENT_FAILURES, StageError) as e:
                    # R-M11-2: the conveyor's input goes forward unedited and is audited
                    degradations.append(
                        self._degradation("conveyance skipped", RunState.CONVEYING, iteration, e)
                    )
                else:
                    rec.drafts.append(
                        DraftRecord(role="conveyor", iteration=iteration, report=draft)
                    )
                await self._verify(iteration, draft, degradations)
                try:
                    outcome: AuditOutcome = await self.stage(
                        RunState.AUDITING,
                        iteration,
                        lambda it=iteration, d=draft: run_auditor(self.ctx, iteration=it, draft=d),
                        lambda o: {
                            "open": [f.id for f in open_findings(o.findings)],
                            "summary": o.summary,
                        },
                    )
                except (*AGENT_FAILURES, StageError) as e:
                    # R-M11-2: deliver with the previous audit's findings (none on iteration 0);
                    # R-M11-6: the engine's own checks still run on the delivered draft, and an
                    # earlier engine finding the revision fixed does not stay open (CRL-30,
                    # `merge_engine_findings`).
                    degradations.append(
                        self._degradation(AUDIT_INCOMPLETE, RunState.AUDITING, iteration, e)
                    )
                    engine = engine_only_findings(
                        draft,
                        self.ctx.pack,
                        iteration,
                        self.ctx.quote_check(),
                        verifier_problems(self.ctx.verifications),
                        self.ctx.figure_problems(draft),
                        self.ctx.overlap_problems(draft),
                        self.ctx.processing_sources(),
                    )
                    findings = merge_engine_findings(findings, engine)
                    rec.findings.extend(engine)
                    break
                findings = outcome.findings
                rec.findings.extend(findings)
                next_stage = decide_next(findings, iteration, self.max_iterations)
                if next_stage == "rendering":
                    break
                iteration += 1
                prior = draft
            rec.iterations = iteration
            await self._probe(draft, iteration)
            await self._challenge(draft, iteration)
            await self._deliver(draft, findings, degradations, iteration)
        except RunCancelled:
            rec.state = RunState.CANCELLED
        except (*AGENT_FAILURES, StageError) as e:
            rec.state = RunState.FAILED
            rec.error = str(e)
        return self._finish()

    def _ranked(self, units: list[RankedUnit]) -> dict[str, Any]:
        """A gating or drafting output's `ranked_units` (CRL-171): absent without a ranker, so
        the output is unchanged."""
        return {} if self.ctx.ranking is None else ranked_output(units)

    async def _rank(self) -> None:
        """`ranking` (CRL-171): with `roles.ranker` set, every unit of the run's sources scored
        against the value statement once, recorded as the stage's output. A ranker that fails
        leaves the units on the lexical weighting: the row records the error, and the report
        names the fallback among its degradations. Unset, nothing runs and nothing is
        recorded."""
        if self.ctx.cfg.roles.ranker is None:
            return
        if await self.observer.cancel_requested():
            raise RunCancelled
        started = self.now()
        try:
            ranking = await self._watched(
                lambda: rank_units(
                    self.ctx.cfg, self.backends, self.ctx.value_statement, self.ctx.sources
                )
            )
        except RunCancelled:  # CRL-148: cut like any other stage, never the lexical fallback
            cut = StageResult(
                stage=RANKING_STAGE,
                iteration=0,
                ok=False,
                error=CANCELLED_IN_STAGE,
                started_at=started,
                finished_at=self.now(),
            )
            self.record.stages.append(cut)
            await self.observer.stage_recorded(self.record, cut)
            raise
        self.ctx.ranking = ranking
        if ranking.error is not None:
            self.ranker_degradation = _short(
                f"{RANKER_FALLBACK}: {' '.join(ranking.error.split())}"
            )
        result = StageResult(
            stage=RANKING_STAGE,
            iteration=0,
            ok=ranking.error is None,
            output=ranking.output().model_dump(mode="json"),
            error=ranking.error,
            started_at=started,
            finished_at=self.now(),
        )
        self.record.stages.append(result)
        await self.observer.stage_recorded(self.record, result)

    async def _overlap(self) -> None:
        """`overlap` (CRL-277): with two or more sources, which of them repeat each other's
        passages (`corelata.overlap`), worked out with no model call, off the event loop, and
        recorded as the stage's output; the gate, the writer and the auditor read the groups, and
        the audit's engine checks the key judgments against them. A check run never has it: the
        report it checks was written from sources the engine did not choose, so it gets no
        overlap finding, and a check of an edited report reads the delivered run's
        (`_execute_edited`)."""
        if len(self.ctx.sources) < 2:
            return
        if await self.observer.cancel_requested():
            raise RunCancelled
        started = self.now()
        sources = self.ctx.sources
        try:
            overlap = await self._watched(lambda: asyncio.to_thread(find_overlap, sources))
        except RunCancelled:  # CRL-148: cut like any other stage
            await self._record_bare(OVERLAP_STAGE, started, error=CANCELLED_IN_STAGE)
            raise
        self.ctx.overlap = overlap
        line = cut_line(overlap)
        self.overlap_degradation = None if line is None else _short(line)
        await self._record_bare(OVERLAP_STAGE, started, output=overlap.model_dump(mode="json"))

    async def _record_bare(
        self,
        stage: str,
        started: datetime,
        *,
        iteration: int = 0,
        output: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> None:
        """Record a stage that is no run state (`overlap`, `challenge`)."""
        result = StageResult(
            stage=stage,
            iteration=iteration,
            ok=error is None,
            output=output,
            error=error,
            started_at=started,
            finished_at=self.now(),
        )
        self.record.stages.append(result)
        await self.observer.stage_recorded(self.record, result)

    async def _verify(self, iteration: int, draft: ReportBody, degradations: list[str]) -> None:
        """`verifying` (CRL-145): with `roles.verifier` set, a verdict for each claim of the
        draft about to be audited, kept on the context for the audit's engine checks. A failure
        after the stage retry degrades the run as a conveyor failure does (R-M11-2): the draft
        is audited without verdicts and the report names the stage as incomplete. Unset, nothing
        runs and nothing is recorded."""
        self.ctx.verifications = []
        if self.ctx.cfg.roles.verifier is None:
            return
        done: dict[str, ClaimVerification] = {}  # verdicts a failed attempt already returned
        try:
            self.ctx.verifications = await self.stage(
                RunState.VERIFYING,
                iteration,
                lambda: run_verifier(self.ctx, iteration=iteration, draft=draft, done=done),
                lambda vs: {"verdicts": [v.model_dump(mode="json") for v in vs]},
            )
        except (*AGENT_FAILURES, StageError) as e:
            degradations.append(
                self._degradation(VERIFICATION_INCOMPLETE, RunState.VERIFYING, iteration, e)
            )

    async def _deliver(
        self,
        draft: ReportBody,
        findings: list[Finding],
        degradations: list[str],
        iteration: int,
        edits: ReportEdits | None = None,
    ) -> None:
        """`rendering`: the delivered report with the engine's metadata, then `completed`. A
        source overlap check the profile set to `fail` on a pack without its rule (CRL-277), then
        a pattern check that read only part of a sentence of the delivered draft (CRL-256), then a
        model whose server cut its prompts (CRL-239), gets a line after the stages' own; the
        challenger's prompts get none, since nothing it does changes the report (CRL-280)."""
        rec = self.record
        degradations = [
            *degradations,
            *map(_short, self.ctx.overlap_unenforced(draft)),
            *map(_short, pattern_cut_lines(self.ctx.pack, draft)),
            *map(_short, prompt_cut_lines(self.log.sizes, self.log.stored_sizes)),
        ]
        marking = None
        if self.checked is None:
            # CRL-169: derived again from the delivered draft, whichever stage wrote it last
            draft, marking = apply_marking(
                self.ctx.sources,
                self.ctx.pack.lexicon,
                draft,
                self.ctx.prior_reports,
                self.ctx.returned,
            )
        still_open = open_findings(findings)
        degraded = still_open or degradations
        status = ReportStatus.FINDINGS_OPEN if degraded else ReportStatus.CLEAN
        rec.state = RunState.RENDERING
        await self.observer.state_changed(rec)
        started = self.now()
        rec.report = Report(
            **draft.model_dump(),
            metadata=ReportMetadata(
                run_id=rec.run_id,
                pack_name=rec.pack_name,
                pack_hash=rec.pack_hash,
                profile=rec.profile,
                iteration=iteration,
                status=status,
                open_findings=[f.id for f in still_open],
                degradations=degradations,
                prior_reports=[
                    PriorReportRef(run_id=r.run_id, title=r.title, accepted_at=r.accepted_at)
                    for r in self.ctx.prior_reports
                ],
                marking=marking,
                edits=edits,
                verifications=list(self.ctx.verifications),
                figures=self.ctx.figure_checks(draft),
            ),
        )
        output: dict[str, Any] = {"status": status.value}
        if self.checked is None:  # CRL-213: a report run's sources, never a check's
            output[COVERAGE] = [c.model_dump(mode="json") for c in self._coverage(rec.report)]
        await self._record_stage(RunState.RENDERING, iteration, started, output=output)
        rec.status = status
        rec.state = RunState.COMPLETED

    def _coverage(self, report: Report) -> list[SourceCoverage]:
        """CRL-213: each source's passages the report cites, read in full without being cited,
        and read in full by no model, from what the run's models answered on; with a ranking,
        the uncited ones by its scores."""
        ranking = self.ctx.ranking
        return source_coverage(
            self.record.sources,  # every unit, the hidden ones included
            cited={ref for claim in report.claims for ref in claim.evidence},
            read=self.ctx.read_refs,
            digested=self.ctx.drafted_digests(),  # CRL-220: those the delivered draft's writer had
            scores=None if ranking is None else ranking.scores,
            method="ranker" if ranking is None else ranking.method,
        )

    async def _probe(self, draft: ReportBody, iteration: int) -> None:
        """CRL-146: the likelihood probe of the delivered draft's key judgments, recorded as the
        `likelihood_probe` stage's output; nothing while `pipeline.likelihood_probe.samples` is 0.
        Advisory: a failed call is recorded in the output and the run goes on unchanged."""
        if not self.ctx.cfg.pipeline.likelihood_probe.samples:
            return
        if await self.observer.cancel_requested():
            raise RunCancelled
        started = self.now()
        try:
            probe = await self._watched(lambda: run_likelihood_probe(self.ctx, draft))
        except RunCancelled:  # CRL-148: cut like any other stage; `probe_of` skips the row
            cut = StageResult(
                stage=PROBE_STAGE,
                iteration=iteration,
                ok=False,
                error=CANCELLED_IN_STAGE,
                started_at=started,
                finished_at=self.now(),
            )
            self.record.stages.append(cut)
            await self.observer.stage_recorded(self.record, cut)
            raise
        result = StageResult(
            stage=PROBE_STAGE,
            iteration=iteration,
            ok=True,
            output=probe.model_dump(mode="json"),
            started_at=started,
            finished_at=self.now(),
        )
        self.record.stages.append(result)
        await self.observer.stage_recorded(self.record, result)

    async def _challenge(self, draft: ReportBody, iteration: int) -> None:
        """CRL-280: with `roles.challenger` set, a counter-case to each key judgment of the
        delivered draft, recorded as the `challenge` stage's output; unset, nothing runs and
        nothing is recorded. Advisory, as the likelihood probe is."""
        if self.ctx.cfg.roles.challenger is None:
            return
        if await self.observer.cancel_requested():
            raise RunCancelled
        started = self.now()
        try:
            found = await self._watched(lambda: run_challenger(self.ctx, draft))
        except RunCancelled:  # CRL-148: cut like any other stage; `challenge_of` skips the row
            await self._record_bare(
                CHALLENGE_STAGE, started, iteration=iteration, error=CANCELLED_IN_STAGE
            )
            raise
        await self._record_bare(
            CHALLENGE_STAGE, started, iteration=iteration, output=found.model_dump(mode="json")
        )

    async def _execute_check(self, report: Source) -> RunRecord:
        """A check run (CRL-94): ingest → structuring → auditing → rendering, with no gate,
        writer, conveyor or loop. The structurer maps the report word for word; a structurer
        failure fails the run, as a writer's does, and an auditor failure degrades it, as in a
        run (R-M11-2). The delivered report is the checked one, with the audit's findings. It has
        no `overlap` stage and gets no source overlap finding (CRL-277)."""
        rec = self.record
        try:
            await self.stage(RunState.INGESTING, 0, self._ingest, lambda d: {"digested": sorted(d)})
            draft = await self.stage(
                RunState.STRUCTURING,
                0,
                lambda: run_structurer(self.ctx, report),
                lambda b: {
                    "title": b.title,
                    "claims": len(b.claims),
                    "unsourced": len(b.unsourced_claims()),
                },
            )
            rec.drafts.append(DraftRecord(role="structurer", iteration=0, report=draft))
            degradations: list[str] = []
            try:
                outcome: AuditOutcome = await self.stage(
                    RunState.AUDITING,
                    0,
                    lambda: run_auditor(
                        self.ctx,
                        iteration=0,
                        draft=draft,
                        suspect_claims=suspect_claims(report, draft),
                    ),
                    lambda o: {
                        "open": [f.id for f in open_findings(o.findings)],
                        "summary": o.summary,
                    },
                )
                findings = outcome.findings
            except (*AGENT_FAILURES, StageError) as e:
                degradations.append(self._degradation(AUDIT_INCOMPLETE, RunState.AUDITING, 0, e))
                findings = engine_only_findings(
                    draft,
                    self.ctx.pack,
                    0,
                    self.ctx.quote_check(),
                    figures=self.ctx.figure_problems(draft),
                    sources=self.ctx.processing_sources(),
                )
            rec.findings.extend(findings)
            await self._deliver(draft, findings, degradations, 0)
        except RunCancelled:
            rec.state = RunState.CANCELLED
        except (*AGENT_FAILURES, StageError) as e:
            rec.state = RunState.FAILED
            rec.error = str(e)
        return self._finish()

    async def _execute_edited(self, report: Source, delivered: DeliveredRun) -> RunRecord:
        """A check of a report the analyst edited after delivery (CRL-168): ingest → structuring
        → auditing → rendering, where the engine aligns the edited report with the delivered one
        (`stages.edits`), the structurer maps only the analyst's sentences (and delivered ones
        left standing for a claim that is gone) and the auditor reads only them. Every other claim
        keeps its evidence, quotes, review mark and the delivered audit's verdicts; the engine's
        own checks run on the whole report. With nothing to check, no model reads the report."""
        rec = self.record
        # CRL-277: the delivered run's source overlap, as recorded there; the edited report's key
        # judgments are checked against it (none for a run with one source, or before CRL-277),
        # whole, below: the audit of the analyst's sentences makes no overlap finding, since its
        # key judgments hold only their claims
        self.ctx.overlap = delivered.overlap
        try:
            await self.stage(RunState.INGESTING, 0, self._ingest, lambda d: {"digested": sorted(d)})
            aligned = await self._align(report, delivered)
            analyst = aligned.new_report()

            async def structure() -> Derived:
                mapped = await run_structurer(self.ctx, analyst) if analyst.units else None
                return derive(aligned, mapped)

            derived = await self.stage(
                RunState.STRUCTURING,
                0,
                structure,
                lambda d: {
                    "title": d.body.title,
                    "claims": len(d.body.claims),
                    "unsourced": len(d.body.unsourced_claims()),
                    **d.edits.model_dump(include={"unchanged", "edited", "added", "removed"}),
                },
            )
            draft = derived.body
            rec.drafts.append(DraftRecord(role="structurer", iteration=0, report=draft))
            degradations: list[str] = []
            audited: list[Finding] | None = None
            if derived.delta.claims:
                try:
                    outcome: AuditOutcome = await self.stage(
                        RunState.AUDITING,
                        0,
                        lambda: run_auditor(
                            self.ctx,
                            iteration=0,
                            draft=derived.delta,
                            suspect_claims=suspect_claims(analyst, derived.delta),
                            edited_report=True,
                        ),
                        lambda o: {
                            "open": [f.id for f in open_findings(o.findings)],
                            "summary": o.summary,
                        },
                    )
                    audited = outcome.findings
                except (*AGENT_FAILURES, StageError) as e:
                    degradations.append(
                        self._degradation(AUDIT_INCOMPLETE, RunState.AUDITING, 0, e)
                    )
            carried = set(aligned.carried)
            sources = self.ctx.processing_sources()  # the delivered run's own (CRL-278)
            merged = merge_findings(
                self.ctx.pack, audited, delivered.findings, carried, delivered.report, sources
            )
            # the engine's own checks run on the whole report (spec §8.4 invariant 1); a rule
            # neither audit has a finding for still gets the engine's failure (R-M11-6)
            figures = self.ctx.figure_problems(draft)
            overlap = self.ctx.overlap_problems(draft)
            findings = apply_engine_checks(
                draft,
                merged,
                self.ctx.pack,
                self.ctx.quote_check(),
                figures=figures,
                overlap=overlap,
                sources=sources,
            )
            have = {f.rule_id for f in findings}
            engine = engine_only_findings(
                draft,
                self.ctx.pack,
                0,
                self.ctx.quote_check(),
                figures=figures,
                overlap=overlap,
                sources=sources,
            )
            findings += [f for f in engine if f.rule_id not in have]
            rec.findings.extend(findings)
            rec.review_marks = list(derived.review_marks)
            await self._deliver(draft, findings, degradations, 0, edits=derived.edits)
        except RunCancelled:
            rec.state = RunState.CANCELLED
        except (*AGENT_FAILURES, StageError) as e:
            rec.state = RunState.FAILED
            rec.error = str(e)
        return self._finish()

    async def _align(self, report: Source, delivered: DeliveredRun) -> Alignment:
        """The edited report aligned with the delivered one as rendered: its pack as snapshotted,
        its sources in full. Off the event loop, since pairing sentences is CPU work that grows
        with the edit (bounded by `edits.PAIR_BUDGET`, CRL-223). A thread cannot be killed, so the
        observer is asked every `CANCEL_POLL_S`, whatever the backend, whether the run was
        cancelled: on a cancel, or when this run's own task is cancelled (a worker stopping), the
        run goes on without waiting for the thread, and `stop` ends the alignment at its next
        pair; its result is dropped."""
        stop = threading.Event()
        task = asyncio.ensure_future(
            asyncio.to_thread(align, report, delivered, self.pack, self.record.sources, stop=stop)
        )
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=CANCEL_POLL_S)
                if done:
                    return task.result()
                if await self._polled_cancel():
                    raise RunCancelled
        finally:
            stop.set()
            if task.done() and not task.cancelled():
                task.exception()  # retrieved, so a failure left behind by a cancel is not logged
            else:
                task.cancel()

    def _check_budgets(self) -> None:
        """Everything the writer may receive in full must leave room in its window (spec §7.4,
        §7.5): a non-digested source (≤ digest_threshold_tokens), a digest request
        (≤ digest_chunk_tokens) and the writer's unit budget, with the earlier judgments'
        budget on top of it when the run reads project memory (CRL-121)."""
        writer = self.ctx.model_key("writer")
        window = self.ctx.cfg.models[writer].context_window
        limit = window - 2000
        p = self.ctx.cfg.pipeline
        budgets = (p.digest_threshold_tokens, p.digest_chunk_tokens, p.writer_unit_budget_tokens)
        if any(b > limit for b in budgets):
            raise StageError(
                "ingesting",
                f"pipeline.digest_threshold_tokens ({p.digest_threshold_tokens}), "
                f"pipeline.digest_chunk_tokens ({p.digest_chunk_tokens}) and "
                f"pipeline.writer_unit_budget_tokens ({p.writer_unit_budget_tokens}) must each "
                f"be at most {limit} for the writer model's context window ({window}); lower them",
            )
        if self.ctx.cfg.roles.ranker is not None and (
            p.writer_unit_budget_tokens + p.ranking.writer_budget_tokens > limit
        ):
            raise StageError(  # CRL-171: the ranked units come on top of the units
                "ingesting",
                f"pipeline.writer_unit_budget_tokens ({p.writer_unit_budget_tokens}) plus "
                f"pipeline.ranking.writer_budget_tokens ({p.ranking.writer_budget_tokens}) must "
                f"be at most {limit} for the writer model's context window ({window}); lower one "
                "of them",
            )
        prior = p.prior_judgments.budget_tokens
        ranked = p.ranking.writer_budget_tokens if self.ctx.cfg.roles.ranker is not None else 0
        also = f"pipeline.ranking.writer_budget_tokens ({ranked}) plus " if ranked else ""
        if self._reads_prior_reports() and p.writer_unit_budget_tokens + ranked + prior > limit:
            raise StageError(  # CRL-121: the earlier judgments come on top of the units
                "ingesting",
                f"pipeline.writer_unit_budget_tokens ({p.writer_unit_budget_tokens}) plus {also}"
                f"pipeline.prior_judgments.budget_tokens ({prior}) must be at most {limit} for "
                f"the writer model's context window ({window}); lower one of them",
            )

    async def _digest(self) -> None:
        """Spec §5.4 and §7.4: digest every source over the threshold, then the largest of the
        rest until the remaining non-digested sources fit the writer's unit budget, so the writer
        sees every source either in full or as a digest."""
        forced = writer_overflow(self.ctx)
        self.ctx.forced_digests = set(forced)
        self.ctx.digests = await run_digests(self.ctx, force=forced)
        self.record.digests = list(self.ctx.digests.values())

    def _check_markings(self) -> None:
        """CRL-169: a report run whose sources do not all state a handling marking, when the pack
        orders its markings or another source states one, stops here, naming each source, before
        any model is called; so does a stated marking the run's lexicon does not list, and, under
        an ordered list, an earlier report the writer would read whose marking is off it, and a
        return's rerun whose returned report's marking is off it or unrecorded. A check run keeps
        the marking of the report it checks."""
        if self.checked is not None:
            return
        ctx = self.ctx
        if errors := run_marking_errors(
            ctx.sources, ctx.pack.lexicon, ctx.prior_reports, ctx.returned
        ):
            raise StageError("ingesting", "; ".join(errors))

    async def _ingest(self) -> dict[str, Any]:
        self._check_markings()
        self._check_budgets()
        await self._digest()
        return self.ctx.digests

    def _finish(self) -> RunRecord:
        self.record.usage = self.log.usage()
        self.record.llm_calls = list(self.log.records)
        return self.record


async def run_report(
    cfg: CorelataConfig,
    sources: list[Source],
    options: RunOptions,
    *,
    backends: dict[str, Backend],
    prompts: PromptLibrary,
    log: CallLog,
    pack: ResolvedPack | None = None,
    now: Callable[[], datetime] = utcnow,
    observer: RunObserver | None = None,
    digests: DigestStore | None = None,
) -> RunRecord:
    if not sources:
        raise ValueError("a run needs at least one source")
    if not options.value_statement.strip():
        raise ValueError("a run needs a value statement")
    if options.max_iterations is not None and not 0 <= options.max_iterations <= 10:
        raise ValueError("max_iterations must be between 0 and 10")
    if options.checked_report is not None or options.derived_from is not None:
        raise ValueError("a report run checks no report; use run_check")
    pack = pack or load_run_pack(cfg, options.profile)
    return await _Run(
        cfg,
        sources,
        options,
        backends=backends,
        prompts=prompts,
        log=log,
        pack=pack,
        now=now,
        observer=observer or NullObserver(),
        digests=digests,
    ).execute()


async def run_check(
    cfg: CorelataConfig,
    sources: list[Source],
    report: Source,
    options: RunOptions,
    *,
    backends: dict[str, Backend],
    prompts: PromptLibrary,
    log: CallLog,
    pack: ResolvedPack | None = None,
    now: Callable[[], datetime] = utcnow,
    observer: RunObserver | None = None,
    digests: DigestStore | None = None,
) -> RunRecord:
    """A check run (CRL-94): audit `report`, a finished report someone else wrote, against the
    pack with `sources` as its evidence. The value statement is optional; there is no project
    memory, no writer and no revision loop."""
    if not sources:
        raise ValueError("a check needs at least one source")
    if report.id != REPORT_ID:
        raise ValueError(f"the checked report's source id must be '{REPORT_ID}'")
    pack = pack or load_run_pack(cfg, options.profile)
    options = replace(options, checked_report=report, prior_reports=None, max_iterations=0)
    return await _Run(
        cfg,
        sources,
        options,
        backends=backends,
        prompts=prompts,
        log=log,
        pack=pack,
        now=now,
        observer=observer or NullObserver(),
        digests=digests,
    ).execute()


async def discover(
    cfg: CorelataConfig,
    sources: list[Source],
    *,
    backends: dict[str, Backend],
    prompts: PromptLibrary,
    log: CallLog,
    audience_hint: str = "",
    pack: ResolvedPack | None = None,
    digests: DigestStore | None = None,
) -> DiscoveryResult:
    if not sources:
        raise ValueError("discovery needs at least one source")
    ctx = _discovery_context(cfg, sources, backends, prompts, log, pack, digests)
    ctx.digests = await run_digests(ctx)
    return await run_discovery(ctx, audience_hint)


async def discover_changes(
    cfg: CorelataConfig,
    sources: list[Source],
    reports: list[CheckedReport],
    *,
    backends: dict[str, Backend],
    prompts: PromptLibrary,
    log: CallLog,
    pack: ResolvedPack | None = None,
    digests: DigestStore | None = None,
) -> tuple[list[CheckedReport], list[JudgmentChangeFound]]:
    """What `sources` change of `reports`, the project's accepted reports, newest accepted first
    (CRL-317): the reports as the check was given them, and what it found (`run_changes`)."""
    if not sources:
        raise ValueError("a check for changes needs at least one source")
    if not reports:
        raise ValueError("the project has no accepted report to check against")
    ctx = _discovery_context(cfg, sources, backends, prompts, log, pack, digests)
    # not in `ctx.forced_digests`: what is digested here is read as its digest alone
    ctx.digests = await run_digests(ctx, force=gate_overflow(ctx))
    return await run_changes(ctx, reports)


def _discovery_context(
    cfg: CorelataConfig,
    sources: list[Source],
    backends: dict[str, Backend],
    prompts: PromptLibrary,
    log: CallLog,
    pack: ResolvedPack | None,
    digests: DigestStore | None,
) -> StageContext:
    """What both kinds of discovery read: the sources as the models see them."""
    pack = pack or load_run_pack(cfg, None)
    visible = model_view(sources)  # CRL-137: no model reads hidden text
    return StageContext(
        cfg=cfg,
        runner=AgentRunner(cfg, backends, prompts, log),
        pack=pack,
        sources=visible,
        index=UnitIndex.from_sources(visible),
        value_statement="",
        digest_store=digests,
    )
