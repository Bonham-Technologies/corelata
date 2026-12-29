"""The alert rule over the hosted crons' events (CRL-312): what is wrong as of a given time, from
the lines `ticks.py` writes. It reads lines and prints JSON; it calls nothing and sends nothing.
README.md § Cron events and the alert rule has the rule in words and an example. Run:

    python cron_rule.py --app corelata=2026-12-22T22:30:00Z [--now TIME] < lines.jsonl"""

import argparse
import json
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ticks import EVENT, MODAL, VERSION

SILENCE = timedelta(minutes=12)  # without a successful tick: critical
FAILED_TICKS = 2  # in a row: critical
CLEAN_TICKS = 2  # in a row, with nothing due or stalled: over
BACKLOG_TICKS = 3  # in a row with work due or stalled: a backlog
SAME_INCIDENT = timedelta(minutes=10)  # between two apps' starts, on the same dependency

SUCCESS = {"idle", "live_worker", "spawn_requested"}
OUTCOMES = SUCCESS | {"failed", "cancelled"}


@dataclass
class Incident:
    """One app's trouble, from its first failed tick or its 12th silent minute."""

    app: str
    opened: datetime
    dependency: str
    level: str = "warning"
    failed_ticks: int = 0
    cleared: datetime | None = None


@dataclass
class AppState:
    app: str
    last_success: datetime | None
    failing: bool = False
    clean: int = 0
    failed_in_a_row: int = 0
    incidents: list[Incident] = field(default_factory=list)
    backlog: list[dict[str, Any]] = field(default_factory=list)

    @property
    def open(self) -> Incident | None:
        last = self.incidents[-1] if self.incidents else None
        return last if last and last.cleared is None else None

    @property
    def state(self) -> str:
        if self.open is None:
            return "clear"
        return "failing" if self.failing else "recovering"


def evaluate(
    events: Iterable[Mapping[str, Any]], now: datetime, monitored: Mapping[str, datetime]
) -> dict[str, Any]:
    """What the rule says at `now` of each app in `monitored`, watched since the time given."""
    ticks = _last_lines(events)
    apps = [
        _follow(app, [t for t in ticks if t["app"] == app and start <= t["at"] <= now], start, now)
        for app, start in sorted(monitored.items())
    ]
    states = {a.app: a for a in apps}
    groups = _grouped([i for a in apps for i in a.incidents])
    incidents = [_incident(group, states) for group in groups]
    # an open incident keeps its worst level, even if the app that reached it has recovered
    levels = {i["level"] for i in incidents if i["cleared"] is None}
    return {
        "now": _text(now),
        "level": next((x for x in ("critical", "warning") if x in levels), "clear"),
        "apps": {a.app: {"state": a.state, "last_success": _text(a.last_success)} for a in apps},
        "incidents": incidents,
        "backlog": [
            {
                "app": a.app,
                "since": _text(a.backlog[0]["at"]),
                "ticks": len(a.backlog),
                "due": a.backlog[-1]["due"],
                "stalled": a.backlog[-1]["stalled"],
            }
            for a in apps
            if len(a.backlog) >= BACKLOG_TICKS
        ],
    }


def _last_lines(events: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The last line of each run, once per run however often the log repeats it, oldest first."""
    ticks: dict[tuple[str, str], dict[str, Any]] = {}
    for e in events:
        if e["kind"] == "tick":
            ticks.setdefault((e["app"], e["tick"]), {**e, "at": _time(e["ts"])})
    return sorted(ticks.values(), key=lambda t: t["at"])


def _follow(app: str, ticks: Iterable[dict[str, Any]], start: datetime, now: datetime) -> AppState:
    s = AppState(app, last_success=None)
    for t in ticks:
        _check_silence(s, start, t["at"])
        if t["due"] or t["stalled"]:
            s.backlog.append(t)
        elif t["due"] is False:  # null: the run failed before it read the queue
            s.backlog.clear()
        if t["outcome"] == "failed":
            _fail(s, t)
        elif t["outcome"] in SUCCESS:
            _succeed(s, t)
    _check_silence(s, start, now)
    return s


def _check_silence(s: AppState, start: datetime, at: datetime) -> None:
    silent_from = (s.last_success or start) + SILENCE
    if at < silent_from:
        return
    if s.open is None:
        s.incidents.append(Incident(s.app, silent_from, MODAL))
    s.incidents[-1].level = "critical"
    s.failing, s.clean = True, 0


def _fail(s: AppState, t: Mapping[str, Any]) -> None:
    s.failing, s.clean = True, 0
    s.failed_in_a_row += 1
    if s.open is None:
        s.incidents.append(Incident(s.app, t["at"], t["dependency"]))
    incident = s.incidents[-1]
    if not incident.failed_ticks:
        incident.dependency = t["dependency"]  # it was silent, and now says what is wrong
    incident.failed_ticks += 1
    if s.failed_in_a_row >= FAILED_TICKS:
        incident.level = "critical"


def _succeed(s: AppState, t: Mapping[str, Any]) -> None:
    s.failing, s.failed_in_a_row, s.last_success = False, 0, t["at"]
    s.clean = 0 if t["due"] or t["stalled"] else s.clean + 1
    if s.open and s.clean >= CLEAN_TICKS:
        s.incidents[-1].cleared = t["at"]


def _grouped(incidents: list[Incident]) -> list[list[Incident]]:
    """Incidents on one dependency that overlap, or start within 10 minutes of each other."""
    groups: list[list[Incident]] = []
    for i in sorted(incidents, key=lambda i: (i.opened, i.app)):
        for group in groups:
            if group[0].dependency == i.dependency and any(
                g.cleared is None or i.opened <= max(g.cleared, g.opened + SAME_INCIDENT)
                for g in group
            ):
                group.append(i)
                break
        else:
            groups.append([i])
    return groups


def _incident(group: list[Incident], states: Mapping[str, AppState]) -> dict[str, Any]:
    over = all(i.cleared for i in group)
    return {
        "dependency": group[0].dependency,
        "level": "critical" if any(i.level == "critical" for i in group) else "warning",
        "opened": _text(group[0].opened),
        "cleared": _text(max(i.cleared for i in group if i.cleared)) if over else None,
        "apps": [
            {
                "app": i.app,
                "state": "clear" if i.cleared else states[i.app].state,
                "opened": _text(i.opened),
                "cleared": _text(i.cleared),
                "failed_ticks": i.failed_ticks,
            }
            for i in group
        ],
    }


def read_lines(lines: Iterable[str]) -> tuple[list[dict[str, Any]], int]:
    """The events among a log's lines, and how many lines name the event but can't be read.
    Whatever the log puts before the JSON is skipped."""
    events, unreadable = [], 0
    for line in lines:
        if EVENT not in line:
            continue
        try:
            e = json.loads(line[line.index("{") :])
            _time(e["ts"])
            known = e["event"] == EVENT and e["v"] == VERSION and e["kind"] in ("phase", "tick")
            if e["kind"] == "tick":
                known = known and e["outcome"] in OUTCOMES
                e["app"], e["tick"], e["dependency"], e["due"], e["stalled"]
        except (ValueError, KeyError, TypeError):
            known = False
        if known:
            events.append(e)
        else:
            unreadable += 1
    return events, unreadable


def _time(text: str) -> datetime:
    at = datetime.fromisoformat(text)
    if at.tzinfo is None:
        raise ValueError(f"a time without a zone: {text}")
    return at.astimezone(UTC)


def _text(at: datetime | None) -> str | None:
    return at.isoformat(timespec="seconds").replace("+00:00", "Z") if at else None


def _monitored(text: str) -> tuple[str, datetime]:
    app, _, start = text.partition("=")
    if not app or not start:
        raise argparse.ArgumentTypeError("write it as NAME=START")
    return app, _time(start)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="What the alert rule says of the crons' lines.")
    parser.add_argument(
        "lines", nargs="?", type=Path, help="a file of log lines (default: standard input)"
    )
    parser.add_argument(
        "--app",
        type=_monitored,
        action="append",
        required=True,
        metavar="NAME=START",
        help="an app to judge, and since when; repeatable",
    )
    parser.add_argument(
        "--now", type=_time, default=datetime.now(UTC), help="judge as of this time (default: now)"
    )
    args = parser.parse_args(argv)
    text = args.lines.read_text(encoding="utf-8") if args.lines else sys.stdin.read()
    events, unreadable = read_lines(text.splitlines())
    result = evaluate(events, args.now, dict(args.app))
    print(json.dumps({**result, "unreadable_lines": unreadable}, indent=2))


if __name__ == "__main__":
    main()
