"""Project memory (CRL-97): the key judgments of the project's earlier accepted reports, as the
writer and the auditor read them, cut to `pipeline.prior_judgments.budget_tokens`."""

import json
from collections.abc import Callable, Sequence
from typing import Any

from corelata.schema import PriorReport
from corelata.stages.context import estimate_tokens


def prior_report_entry(report: PriorReport) -> dict[str, Any]:
    """One earlier report in the writer's and the auditor's input: its run id, title, the date
    it was accepted and its key judgments (text and confidence)."""
    return {
        "run_id": report.run_id,
        "title": report.title,
        "date": report.accepted_at.date().isoformat(),
        "key_judgments": [j.model_dump(mode="json") for j in report.key_judgments],
    }


def cut_from[R](
    found: Sequence[R],
    entry: Callable[[R], dict[str, Any]],
    *,
    budget_tokens: int,
    bytes_per_token: float,
) -> int:
    """How many of `found`, newest first, a model reads: reports are taken while their entries
    fit `budget_tokens`; the first that does not fit and every older one are cut, so the oldest
    go first."""
    spent = 0
    for n, report in enumerate(found):
        text = json.dumps(entry(report), ensure_ascii=False)
        spent += estimate_tokens(text, bytes_per_token)
        if spent > budget_tokens:
            return n
    return len(found)


def select_prior_reports(
    found: Sequence[PriorReport], *, max_reports: int, budget_tokens: int, bytes_per_token: float
) -> list[PriorReport]:
    """`found` newest first, at most `max_reports` of them, each marked `cut` or not
    (`cut_from`)."""
    taken = found[:max_reports]
    kept = cut_from(
        taken, prior_report_entry, budget_tokens=budget_tokens, bytes_per_token=bytes_per_token
    )
    return [r.model_copy(update={"cut": n >= kept}) for n, r in enumerate(taken)]
