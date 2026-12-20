"""The model bake-off suite (CRL-250): `corelata bench --scenarios bakeoff` runs one candidate
model in every chat role over the `real` set and the bake-off's own scenarios, then scores two
jobs, drafting (the report scenarios) and auditing (the check scenarios), and appends one row per
job to a ledger in the Bonham Technologies model results format. The suites' manifests
(`corelata-drafting.json`, `corelata-auditing.json`) fix the dataset, metrics, floor, grader and
settings of each suite version; docs/model-bakeoff.md says how to run and read it."""

from typing import Any

from corelata.bench.bakeoff.ledger import (
    LEDGER_COLUMNS,
    append_rows,
    ledger_error,
    ledger_row,
    run_date,
)
from corelata.bench.bakeoff.manifest import JOBS, ManifestError, load_manifests, suite_digest
from corelata.bench.bakeoff.options import (
    Candidate,
    UsageError,
    add_arguments,
    bakeoff_config,
    http_stop,
    read_candidate,
)
from corelata.bench.bakeoff.score import JobScore, job_scores
from corelata.bench.schema import BenchReport
from corelata.scenarios import Scenario

__all__ = [
    "JOBS",
    "LEDGER_COLUMNS",
    "Candidate",
    "JobScore",
    "ManifestError",
    "UsageError",
    "add_arguments",
    "append_rows",
    "bakeoff_config",
    "first_failure",
    "http_stop",
    "ledger_error",
    "ledger_rows",
    "load_manifests",
    "read_candidate",
    "suite_digest",
]


def first_failure(report: BenchReport) -> str | None:
    """None when any of the bench's model calls was answered; else what failed first: an HTTP
    status when one is known (never a body), so a wrong key or an empty account is named."""
    runs = [run for s in report.scenarios for run in s.runs if not run.capped]
    if any(run.answered_calls for run in runs):
        return None
    statuses = [status for run in runs for status in run.http_status_failures]
    return f"HTTP {statuses[0]}" if statuses else "no call was answered"


def ledger_rows(
    report: BenchReport,
    scenarios: list[Scenario],
    manifests: dict[str, dict[str, Any]],
    candidate: Candidate,
    *,
    interrupted: bool = False,
) -> list[dict[str, str]]:
    """The drafting and the auditing row of one bench."""
    date = run_date(report.started_at)
    return [
        ledger_row(score, manifests[score.job], candidate, date=date, repeat=report.repeat)
        for score in job_scores(report, scenarios, interrupted=interrupted)
    ]
