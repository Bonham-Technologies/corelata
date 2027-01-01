"""What new sources change of the project's accepted reports (CRL-317): one call of the gate's
model over the sources' passages, as in discovery, and the key judgments, stated assumptions and
indicators of the accepted reports, newest first, cut to `pipeline.prior_judgments.budget_tokens`.
It proposes; it never edits an accepted report and never starts a run."""

import json
from collections.abc import Sequence
from typing import Any

from corelata.schema import (
    ChangeEffect,
    ChangePassage,
    ChangesResult,
    CheckedReport,
    JudgmentChangeFound,
    SourceChange,
)
from corelata.stages.context import StageContext, StageError, estimate_tokens
from corelata.stages.gate import select_units
from corelata.stages.prior import cut_from
from corelata.text import clean_text

ROLE = "gate"  # its model reads the project's sources already
PROMPT_ID = "changes"
STAGE = "checking for changes"
# Tokens of the model's window kept free of the input's budgets, as `pipeline._check_budgets` does
MARGIN_TOKENS = 2000
_FIRST = (ChangeEffect.CONTRADICTS, ChangeEffect.INDICATOR_OBSERVED, ChangeEffect.SUPPORTS)


def report_entry(report: CheckedReport) -> dict[str, Any]:
    """One accepted report in the input: its judgments and indicators numbered as the answer
    names them, its assumptions with what changes if they are wrong."""
    return {
        "run_id": report.run_id,
        "title": report.title,
        "date": report.accepted_at.date().isoformat(),
        "key_judgments": [
            {"n": n} | j.model_dump(mode="json")
            for n, j in enumerate(report.key_judgments, start=1)
        ],
        "assumptions": [a.model_dump(mode="json") for a in report.assumptions],
        "indicators": [
            {"n": n} | i.model_dump(mode="json") for n, i in enumerate(report.indicators, start=1)
        ],
    }


def select_reports(ctx: StageContext, found: Sequence[CheckedReport]) -> list[CheckedReport]:
    """`found`, newest accepted first, at most `max_reports`, each marked `cut` or not."""
    prior = ctx.cfg.pipeline.prior_judgments
    taken = found[: prior.max_reports]
    kept = cut_from(
        taken,
        report_entry,
        budget_tokens=prior.budget_tokens,
        bytes_per_token=ctx.bytes_per_token(ROLE),
    )
    return [r.model_copy(update={"cut": n >= kept}) for n, r in enumerate(taken)]


def _check_window(ctx: StageContext, entries: list[dict[str, Any]]) -> None:
    """The passages' budget and the reports must leave room in the model's window."""
    p = ctx.cfg.pipeline
    window = ctx.cfg.models[ctx.model_key(ROLE)].context_window
    limit = window - MARGIN_TOKENS
    text = json.dumps(entries, ensure_ascii=False)
    reports = estimate_tokens(text, ctx.bytes_per_token(ROLE))
    if p.gate_unit_budget_tokens + reports > limit:
        raise StageError(
            STAGE,
            f"pipeline.gate_unit_budget_tokens ({p.gate_unit_budget_tokens}) plus the accepted "
            f"reports' judgments ({reports} tokens, at most pipeline.prior_judgments.budget_tokens"
            f", {p.prior_judgments.budget_tokens}) must be at most {limit} for the gate model's "
            f"context window ({window}); lower one of them",
        )


def _errors(
    ctx: StageContext, reports: dict[str, CheckedReport], reply: ChangesResult
) -> list[str]:
    """What is wrong with the answer, every error at once for the one repair turn."""
    errors: list[str] = []
    seen: set[tuple[str, int, ChangeEffect, int | None]] = set()
    for i, c in enumerate(reply.changes):
        at = f"changes[{i}]"
        if not c.evidence:
            errors.append(f"{at}: cite at least one ref in evidence")
        errors += [f"{at}: {e}" for e in ctx.check_refs(c.evidence)]
        if not clean_text(c.reason).strip():
            errors.append(f"{at}: give one sentence as the reason")
        report = reports.get(c.run_id)
        if report is None:
            errors.append(
                f"{at}: '{c.run_id}' is not the run_id of a report given; copy one exactly"
            )
            continue
        errors += [f"{at}: {e}" for e in _number_errors(report, c)]
        key = (c.run_id, c.judgment, c.effect, c.indicator)
        if key in seen:
            errors.append(f"{at}: repeats an earlier entry; give each once with all its evidence")
        seen.add(key)
    return errors


def _number_errors(report: CheckedReport, c: SourceChange) -> list[str]:
    """What is wrong with the numbers that say which judgment and indicator the entry means."""
    errors = []
    if not 1 <= c.judgment <= len(report.key_judgments):
        errors.append(
            f"judgment {c.judgment} is not a key judgment of report {report.run_id}, which has "
            f"{len(report.key_judgments)}"
        )
    if c.effect is not ChangeEffect.INDICATOR_OBSERVED:
        if c.indicator is not None:
            errors.append(f'indicator must be null with effect "{c.effect.value}"')
        return errors
    if c.indicator is None or not 1 <= c.indicator <= len(report.indicators):
        errors.append(
            f'effect "indicator_observed" needs the number of one of the {len(report.indicators)} '
            f"indicators of report {report.run_id}"
        )
        return errors
    moves = report.indicators[c.indicator - 1].judgment
    if moves is not None and moves != c.judgment:
        errors.append(f"indicator {c.indicator} bears on key judgment {moves}, not {c.judgment}")
    return errors


def _passage(ctx: StageContext, ref: str) -> ChangePassage:
    source, unit = ctx.index.get(ref)
    return ChangePassage(
        ref=ref,
        source_name=source.name,
        locator=unit.locator,
        text=unit.text,
        suspect=bool(unit.meta.get("suspect")),
    )


def _found(ctx: StageContext, report: CheckedReport, c: SourceChange) -> JudgmentChangeFound:
    judgment = report.key_judgments[c.judgment - 1]
    return JudgmentChangeFound(
        run_id=report.run_id,
        judgment=c.judgment,
        judgment_text=judgment.text,
        confidence=judgment.confidence,
        effect=c.effect,
        indicator=None if c.indicator is None else report.indicators[c.indicator - 1].text,
        passages=[_passage(ctx, ref) for ref in dict.fromkeys(c.evidence)],
        reason=" ".join(clean_text(c.reason).split()),
    )


async def run_changes(
    ctx: StageContext, found: Sequence[CheckedReport]
) -> tuple[list[CheckedReport], list[JudgmentChangeFound]]:
    """The reports the check was given, those left out marked `cut`, and what it found, in the
    order of the reports and their judgments, what speaks against a judgment first."""
    reports = select_reports(ctx, found)
    read = [r for r in reports if not r.cut]
    if not read:
        budget = ctx.cfg.pipeline.prior_judgments.budget_tokens
        raise StageError(
            STAGE,
            "the newest accepted report's judgments alone are over "
            f"pipeline.prior_judgments.budget_tokens ({budget}); raise it",
        )
    entries = [report_entry(r) for r in read]
    _check_window(ctx, entries)
    about = "\n".join(
        line
        for r in read
        for line in (
            *(j.text for j in r.key_judgments),
            *(a.text for a in r.assumptions),
            *(i.text for i in r.indicators),
        )
    )
    refs = select_units(ctx, ctx.cfg.pipeline.gate_unit_budget_tokens, about)
    by_id = {r.run_id: r for r in read}
    reply = await ctx.runner.run(
        role=ROLE,
        model_key=ctx.model_key(ROLE),
        prompt_id=PROMPT_ID,
        prompt_vars={"tone": ctx.pack.tone},
        payload={
            "task": "changes",
            "reports": entries,
            "digests": ctx.digest_payload(),
            "units": ctx.unit_payload(refs),
        },
        output_type=ChangesResult,
        validate=lambda r: _errors(ctx, by_id, r),
    )
    order = {r.run_id: n for n, r in enumerate(read)}
    changes = sorted(
        reply.changes, key=lambda c: (order[c.run_id], c.judgment, _FIRST.index(c.effect))
    )
    return reports, [_found(ctx, by_id[c.run_id], c) for c in changes]
