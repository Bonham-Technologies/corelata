"""What `corelata bench` reports (spec §13): one result per scenario run, rule tallies across
runs, and agreement rates. Exported as `bench-report.schema.json`."""

from datetime import datetime

from pydantic import BaseModel, Field, computed_field

from corelata.schema import ReportStatus, RunState, Substance


class Rate(BaseModel):
    """Agreements over decided cases; a case the scenario does not specify is not counted."""

    agree: int = 0
    total: int = 0

    @computed_field  # type: ignore[prop-decorator]
    @property
    def ratio(self) -> float | None:
        return None if self.total == 0 else round(self.agree / self.total, 4)

    def add(self, agreed: bool | None) -> None:
        if agreed is None:
            return
        self.total += 1
        self.agree += int(agreed)


class RuleTally(BaseModel):
    """How one rule behaved across every audited iteration the scenarios specify."""

    expected: int = 0  # times the rule was expected to fail
    hit: int = 0  # expected and did fail
    missed: int = 0  # expected, did not fail (or the iteration was never audited)
    unexpected: int = 0  # failed in an iteration that did not expect it


class GateResult(BaseModel):
    """The gate's verdict in one run (R-M12-6), so a reader sees why a run stopped there."""

    supported: bool
    substance: Substance
    reasons: list[str] = Field(default_factory=list)


class RejectedReplies(BaseModel):
    """One role's structured calls in a run (CRL-318)."""

    invalid_replies: int = 0
    repair_turns: int = 0
    failed_after_repair: int = 0


class RunResult(BaseModel):
    repeat: int
    ok: bool  # the run produced a record (even a failed one); False means an exception
    error: str | None = None
    state: RunState | None = None
    status: ReportStatus | None = None
    iterations: int | None = None
    gate: GateResult | None = None  # None: the run errored, or ended before the gate answered
    duration_s: float = 0.0
    # CRL-170: wall seconds per stage (`ingesting`, `gating`, ...), summed over its iterations
    # and attempts, in the order the run first entered each; empty for an errored run
    stage_s: dict[str, float] = Field(default_factory=dict)
    calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    mismatches: list[str] = Field(default_factory=list)  # from scenarios.compare
    gate_agree: bool | None = None  # None: the scenario does not specify the gate
    rules_agree: bool | None = None  # None: the scenario lists no failing rules
    state_agree: bool | None = None  # None only for an errored run
    # CRL-250: what the model bake-off scores (`corelata.bench.bakeoff`), from the run's call
    # records. Every field has a default, so a bench.json written before them still loads.
    answered_calls: int = 0  # calls the server answered, whether or not the reply parsed
    # calls the server may have billed with no token count recorded: an answered reply without
    # usage (or cut at the output limit), and a timeout, cut stream or malformed reply
    calls_without_usage: int = 0
    invalid_replies: int = 0  # replies rejected as invalid output, repair turns' included
    repair_turns: int = 0  # structured calls whose first reply was rejected
    failed_after_repair: int = 0  # structured calls whose repaired reply was rejected too
    # CRL-318: the three counts above by the role that made the call; only roles with a rejected
    # reply are listed. A site can run each role on its own model.
    rejected_by_role: dict[str, RejectedReplies] = Field(default_factory=dict)
    # the HTTP status of each call that failed with one; a 403 that reads as a moderation
    # refusal after the run's model answered refuses one request and is not listed
    http_status_failures: list[int] = Field(default_factory=list)
    # the expectations that do not rest on the model's audit of its own drafts: the end state,
    # the gate, report_excludes, cited, hidden and suspect units, unmatched values, conflicting
    # sources, and no engine failure of a rules_must_fail rule (a trap) left open on the
    # delivered report; and how many held
    independent_expectations: int = 0
    independent_passed: int = 0
    # a check run's last completed audit: rule id -> the auditor's own verdict, `engine_check`
    # where it did not fail the rule and the engine did; empty for a report run or no audit
    verdicts: dict[str, str] = Field(default_factory=dict)
    capped: bool = False  # never started: the bench stopped first (an HTTP cap)

    @property
    def agree(self) -> bool:
        return self.ok and not self.mismatches


class ScenarioResult(BaseModel):
    name: str
    description: str
    runs: list[RunResult]


class BenchSummary(BaseModel):
    scenarios: int
    runs: int
    errors: int
    full_agreement: Rate  # compare() found nothing to object to
    gate_agreement: Rate
    rule_agreement: Rate
    state_agreement: Rate
    tokens_in: int
    tokens_out: int
    duration_s: float
    # CRL-170: each stage's wall seconds over every run, in the order the runs entered them
    stage_s: dict[str, float] = Field(default_factory=dict)


class BenchReport(BaseModel):
    corelata_version: str
    started_at: datetime
    finished_at: datetime
    config_hash: str
    models: dict[str, str]  # role -> model id sent to the server
    scenarios_dir: str
    # CRL-250: every directory the set played, when it is more than `scenarios_dir`
    scenario_dirs: list[str] = Field(default_factory=list)
    repeat: int
    scenarios: list[ScenarioResult]
    rules: dict[str, RuleTally]  # rule id -> tally, sorted by id
    summary: BenchSummary
