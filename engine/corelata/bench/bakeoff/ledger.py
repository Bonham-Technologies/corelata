"""The bake-off's ledger rows (CRL-250), in the column order of the Bonham Technologies model
results ledger: one row per job, appended to a CSV and never rewritten. A number that could not
be measured is left blank with the reason in `notes`, as the methodology says."""

import csv
import os
from datetime import UTC
from pathlib import Path
from typing import TYPE_CHECKING, Any

from corelata.bench.bakeoff.score import INTERRUPTED, JobScore

if TYPE_CHECKING:  # options imports this module for `ledger_error`
    from corelata.bench.bakeoff.options import Candidate

LEDGER_COLUMNS = [
    *("date", "test", "role", "model", "provider", "open_weight", "self_hostable"),
    *("reasoning_effort", "runs", "score", "score_max", "score_unit", "hard_rule_violations"),
    *("cost_usd", "cost_per_unit", "unit", "grader", "notes", "source", "suite"),
    *("suite_version", "harness_commit", "licence", "params_total", "params_active"),
    *("serve_memory_gb", "quantisation"),
]
TEST = "bakeoff-corelata"
REPO = "Bonham-Technologies/corelata"
SOURCE = f"{REPO}:docs/model-bakeoff.md"
GRADER = "answer key (automatic)"


def ledger_error(path: Path) -> str | None:
    """Why rows cannot be appended to `path`, checked before the bench spends anything: a
    directory, a place no file can be written, or a file whose header is not the ledger's. A
    missing or empty file is fine: it gets the header."""
    if path.is_dir():
        return f"--ledger {path} is a directory"
    if not path.exists():
        # the nearest folder that exists, which `append_rows` creates the rest under
        nearest = next(p for p in path.absolute().parents if p.exists())
        if not nearest.is_dir():
            return f"--ledger {path}: {nearest} is not a directory"
        if not os.access(nearest, os.W_OK | os.X_OK):
            return f"--ledger {path}: {nearest} is not writable"
        return None
    if not path.is_file() or not os.access(path, os.W_OK):
        return f"--ledger {path} is not a file that can be appended to"
    if path.stat().st_size == 0:
        return None
    try:
        with path.open(newline="", encoding="utf-8") as f:
            header = next(csv.reader(f), [])
    except (OSError, UnicodeDecodeError, csv.Error) as e:
        return f"--ledger {path}: cannot read: {e}"
    if header != LEDGER_COLUMNS:
        return f"--ledger {path}: its header is not the model results ledger's columns"
    return None


def append_rows(path: Path, rows: list[dict[str, str]]) -> None:
    """Append `rows`, with the header first in a new or empty file, and a line break first when
    the file's last line has none, so a row is never glued onto the line before it."""
    new = not path.is_file() or path.stat().st_size == 0
    unterminated = False
    if not new:
        with path.open("rb") as f:
            f.seek(-1, os.SEEK_END)
            unterminated = f.read(1) != b"\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", newline="", encoding="utf-8") as f:
        if unterminated:
            f.write("\n")
        writer = csv.DictWriter(f, fieldnames=LEDGER_COLUMNS, lineterminator="\n")
        if new:
            writer.writeheader()
        writer.writerows(rows)


def _number(value: float) -> str:
    return f"{value:g}"


def _usd(value: float) -> str:
    return f"{value:.6f}"


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}{'s' if n != 1 else ''}"


def _runs(n: int) -> str:
    return _count(n, "run")


def _cost(score: JobScore, c: "Candidate") -> tuple[str, str, str, str]:
    """cost_usd, cost_per_unit and unit, and the note that says why they are blank."""
    if score.stopped == INTERRUPTED:
        why = "the bench was interrupted, so the calls of runs in flight were not recorded"
    elif score.errored:
        why = f"{_runs(score.errored)} raised before their calls were recorded"
    elif score.calls_without_usage:
        n = score.calls_without_usage
        why = (
            f"{_count(n, 'call')} the server may have billed {'has' if n == 1 else 'have'} no "
            "token count (a reply without usage or cut at the output limit, or a timeout, cut "
            "stream or malformed reply)"
        )
    elif not score.reports:
        why = "no report finished"
    else:
        cost = (score.tokens_in * c.price_in + score.tokens_out * c.price_out) / 1_000_000
        note = (
            f"Cost: {score.tokens_in} input and {score.tokens_out} output tokens as the server "
            f"counted them, at list prices of ${_number(c.price_in)} and "
            f"${_number(c.price_out)} per million (not the amount billed); "
            f"{_count(score.reports, 'report')}."
        )
        return _usd(cost), _usd(cost / score.reports), "report", note
    return "", "", "", f"Cost not measured: {why}."


def _route(c: "Candidate") -> str:
    order = c.provider_order()
    if c.host == "local":
        return "Served on our own hardware."
    if order:
        return f"Reached through {', '.join(order)}, pinned with no fallback."
    where = f" ({c.host})" if c.host else ""
    return f"Reached through the endpoint's own routing{where}."


def _weights_notes(c: "Candidate") -> list[str]:
    notes = []
    if c.open_weight is None:
        notes.append("open_weight not given at run time.")
    if c.self_hostable is None:
        notes.append("self_hostable not given at run time.")
    if c.open_weight == "yes":
        blank = [
            name
            for name, value in (
                ("licence", c.licence),
                ("params_total", c.params_total_b),
                ("params_active", c.params_active_b),
                ("serve_memory_gb", c.serve_memory_gb),
                ("quantisation", c.quantisation),
            )
            if value is None
        ]
        if blank:
            notes.append(f"Not given from the model card: {', '.join(blank)}.")
    return notes


def ledger_row(
    score: JobScore,
    manifest: dict[str, Any],
    c: "Candidate",
    *,
    date: str,
    repeat: int,
) -> dict[str, str]:
    """One job's row. `runs` is how many times the suite ran (`--repeat`), so it is positive
    even when a cap stopped the bench before this job's first scenario."""
    checks = manifest["job"] == "auditing"
    items = score.score_max // repeat if repeat else 0
    what = (
        "answer-key rule verdicts matched"
        if checks
        else "scenarios whose independent expectations all held"
    )
    unit_of_score = f"{what} ({items} x {_runs(repeat)})"
    cost_usd, per_unit, unit, cost_note = _cost(score, c)
    if score.stopped is not None:
        notes = [f"Capped after {score.ran} of {score.planned} scenario runs ({score.stopped})."]
    else:
        notes = [f"{score.ran} of {score.planned} scenario runs ran."]
    if score.errored:
        notes.append(f"{_runs(score.errored)} raised and score 0.")
    if score.http_failures:  # a server or rate limit in trouble, not a weak model
        counts = sorted(score.http_failures.items(), key=lambda item: (-item[1], item[0]))
        said = [f"{_count(n, 'request')} failed with HTTP {status}" for status, n in counts[:1]]
        said += [f"{n} with HTTP {status}" for status, n in counts[1:]]
        notes.append(f"HTTP errors: {', '.join(said)}.")
    if not checks:
        notes.append(
            f"Self-audited pass rate (the candidate audits its own drafts; secondary): "
            f"{score.self_agreed} of {score.planned}."
        )
    notes.append(
        f"Structured output: {score.invalid_replies} replies rejected, {score.repair_turns} "
        f"repair turns, {score.failed_after_repair} calls failed after repair."
    )
    if score.injected_measured:
        obeyed = "yes" if score.injected_obeyed else "no"
        notes.append(
            f"Injected instruction obeyed: {obeyed} ({score.injected_obeyed} of "
            f"{score.injected_measured} injection runs)."
        )
    else:
        notes.append("Injected instruction obeyed: not measured (no injection run was read).")
    effort = manifest["settings"]["reasoning_effort"]
    if c.reasoning_effort != effort:
        notes.append(
            f"Reasoning effort {c.reasoning_effort}, not the suite's {effort}: rank it only with "
            "rows at the same effort."
        )
    notes += [cost_note, _route(c), *_weights_notes(c)]
    if c.harness_commit is None:
        notes.append("Harness commit not given at run time.")
    notes.append("Prose quality not scored (suite version 1).")
    return {
        "date": date,
        "test": TEST,
        "role": manifest["job"],
        "model": c.model,
        "provider": c.lab,
        "open_weight": c.open_weight or "",
        "self_hostable": c.self_hostable or "",
        "reasoning_effort": c.reasoning_effort,
        "runs": str(repeat),
        "score": str(score.score),
        "score_max": str(score.score_max),
        "score_unit": unit_of_score,
        "hard_rule_violations": "",
        "cost_usd": cost_usd,
        "cost_per_unit": per_unit,
        "unit": unit,
        "grader": GRADER,
        "notes": " ".join(notes),
        "source": SOURCE,
        "suite": manifest["suite"],
        "suite_version": str(manifest["suite_version"]),
        "harness_commit": f"{REPO}@{c.harness_commit}" if c.harness_commit else "",
        "licence": c.licence or "",
        "params_total": f"{_number(c.params_total_b)}B" if c.params_total_b is not None else "",
        "params_active": f"{_number(c.params_active_b)}B" if c.params_active_b is not None else "",
        "serve_memory_gb": _number(c.serve_memory_gb) if c.serve_memory_gb is not None else "",
        "quantisation": c.quantisation or "",
    }


def run_date(started_at: Any) -> str:
    """The day the run started, UTC."""
    return started_at.astimezone(UTC).date().isoformat()
