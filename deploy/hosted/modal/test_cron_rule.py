"""CRL-312: the alert rule over the hosted crons' lines, by a fake UTC clock."""

import itertools
import json
import shlex
from datetime import UTC, datetime, timedelta

import pytest

import cron_rule
from cron_rule import evaluate, read_lines
from settings import HERE

EXAMPLE = HERE / "cron_events.example.jsonl"
README = HERE.parent / "README.md"
DAY = datetime(2026, 12, 22, 22, 0, tzinfo=UTC)
START = {"corelata": DAY}
BOTH = {"coglossa": DAY, "corelata": DAY}
_ids = itertools.count()


def at(minute, second=0):
    return DAY + timedelta(minutes=minute, seconds=second)


def tick(minute, outcome="idle", app="corelata", second=0, **fields):
    """A run's last line, as ticks.py writes it."""
    failed = outcome == "failed"
    return {
        "event": "hosted_cron",
        "v": 1,
        "kind": "tick",
        "tick": f"t{next(_ids)}",
        "ts": at(minute, second).isoformat().replace("+00:00", "Z"),
        "app": app,
        "dependency": "shared-postgres",
        "phase": "orphan_sweep" if failed else None,
        "attempt": 1,
        "elapsed_ms": 900,
        "outcome": outcome,
        "error": "ConnectionTimeout" if failed else None,
        "decision": "unknown" if failed else "none",
        "due": None if failed else False,
        "stalled": None if failed else False,
        **fields,
    }


def test_healthy_idle_ticks_raise_nothing():
    result = evaluate([tick(m) for m in range(2, 60, 5)], at(60), START)
    assert result == {
        "now": "2026-12-22T23:00:00Z",
        "level": "clear",
        "apps": {"corelata": {"state": "clear", "last_success": "2026-12-22T22:57:00Z"}},
        "incidents": [],
        "backlog": [],
    }


def test_the_first_failed_tick_warns_and_the_second_in_a_row_is_critical():
    events = [tick(2), tick(7, "failed")]
    assert evaluate(events, at(8), START)["level"] == "warning"
    events.append(tick(12, "failed"))
    result = evaluate(events, at(13), START)
    assert result["level"] == "critical"
    [incident] = result["incidents"]
    assert incident["opened"] == "2026-12-22T22:07:00Z"
    assert incident["apps"][0]["failed_ticks"] == 2


def test_a_success_between_two_failures_keeps_it_a_warning_but_does_not_end_it():
    events = [tick(2), tick(7, "failed"), tick(12), tick(17, "failed"), tick(22)]
    result = evaluate(events, at(23), START)
    assert result["level"] == "warning"
    [incident] = result["incidents"]
    assert incident["cleared"] is None and incident["apps"][0]["state"] == "recovering"


def test_two_clean_ticks_end_it():
    events = [tick(2), tick(7, "failed"), tick(12), tick(17)]
    result = evaluate(events, at(18), START)
    assert result["level"] == "clear" and result["apps"]["corelata"]["state"] == "clear"
    assert result["incidents"][0]["cleared"] == "2026-12-22T22:17:00Z"


@pytest.mark.parametrize("queue", [{"due": True}, {"stalled": True}])
def test_a_tick_with_work_waiting_is_not_clean(queue):
    events = [tick(2), tick(7, "failed"), tick(12), tick(17, "live_worker", **queue), tick(22)]
    assert evaluate(events, at(23), START)["level"] == "warning"
    assert evaluate([*events, tick(27)], at(28), START)["level"] == "clear"


def test_a_cancelled_tick_is_neither_a_success_nor_a_failure():
    cancelled = tick(12, "cancelled", due=None, stalled=None)
    alone = evaluate([tick(7), cancelled], at(13), START)
    assert alone["level"] == "clear"
    between = [tick(2), tick(7, "failed"), cancelled, tick(13, "failed")]
    assert evaluate(between, at(13), START)["level"] == "critical"


def test_one_lost_tick_is_no_alert_and_two_are():
    assert evaluate([tick(2), tick(12)], at(13), START)["incidents"] == []
    [incident] = evaluate([tick(2), tick(17)], at(18), START)["incidents"]
    assert incident["dependency"] == "modal" and incident["level"] == "critical"
    assert incident["opened"] == "2026-12-22T22:14:00Z"  # 12 minutes after the last success


def test_silence_since_monitoring_started_is_critical_after_12_minutes():
    assert evaluate([], at(11, 59), START)["level"] == "clear"
    result = evaluate([], at(12), START)
    assert result["level"] == "critical"
    assert result["apps"]["corelata"] == {"state": "failing", "last_success": None}
    assert result["incidents"][0]["apps"][0]["failed_ticks"] == 0


def test_silence_after_a_single_failure_becomes_critical():
    events = [tick(2), tick(7, "failed")]
    result = evaluate(events, at(14), START)
    assert result["level"] == "critical"
    [incident] = result["incidents"]
    assert incident["dependency"] == "shared-postgres"  # what the failure named


def test_a_failure_after_silence_names_the_dependency():
    [incident] = evaluate([tick(2), tick(20, "failed")], at(21), START)["incidents"]
    assert incident["dependency"] == "shared-postgres"
    assert incident["opened"] == "2026-12-22T22:14:00Z"


def test_a_successful_retry_is_no_failure():
    failed = tick(7, "failed", kind="phase", tick="r")
    retried = tick(7, "ok", kind="phase", tick="r", attempt=2)
    events = [tick(2), failed, retried, tick(7, tick="r", attempt=2, second=30)]
    result = evaluate(events, at(8), START)
    assert result["level"] == "clear" and result["incidents"] == []


def test_a_repeated_line_counts_once():
    failed = tick(7, "failed")
    result = evaluate([tick(2), failed, dict(failed), dict(failed)], at(8), START)
    assert result["level"] == "warning"
    assert result["incidents"][0]["apps"][0]["failed_ticks"] == 1


def test_lines_out_of_order_read_the_same():
    events = [tick(2), tick(7, "failed"), tick(12, "failed"), tick(17)]
    assert evaluate(events[::-1], at(18), START) == evaluate(events, at(18), START)


@pytest.mark.parametrize(
    ("outcome", "queue"),
    [("live_worker", {"due": True, "stalled": False}), ("spawn_requested", {"stalled": True})],
)
def test_a_backlog_is_its_own_finding(outcome, queue):
    busy = [tick(m, outcome, **queue) for m in (7, 12, 17)]
    assert evaluate([tick(2), *busy[:2]], at(13), START)["backlog"] == []
    result = evaluate([tick(2), *busy], at(18), START)
    assert result["level"] == "clear" and result["incidents"] == []
    [backlog] = result["backlog"]
    assert backlog["since"] == "2026-12-22T22:07:00Z" and backlog["ticks"] == 3
    assert evaluate([tick(2), *busy, tick(22)], at(23), START)["backlog"] == []


def test_a_tick_that_failed_before_the_queue_check_does_not_end_a_backlog():
    busy = [tick(m, "live_worker", due=True) for m in (2, 7)]
    later = [tick(12, "failed"), tick(17, "live_worker", due=True)]
    assert evaluate([*busy, *later], at(18), START)["backlog"][0]["ticks"] == 3


def december_22():
    """The two failure windows of 2026-12-22, the apps 52 seconds apart."""
    return [
        tick(33, app="coglossa", second=-2),
        tick(33, second=50),
        tick(38, "failed", app="coglossa", second=-2),
        tick(38, "failed", second=50),
        tick(43, "failed", app="coglossa", second=-2),
        tick(43, "failed", second=50),
    ]


def test_december_22_is_one_incident():
    monitored = {"coglossa": at(30), "corelata": at(30)}
    result = evaluate(december_22(), at(44), monitored)
    [incident] = result["incidents"]
    assert incident["dependency"] == "shared-postgres" and incident["level"] == "critical"
    assert incident["opened"] == "2026-12-22T22:37:58Z"
    assert [(a["app"], a["state"], a["failed_ticks"]) for a in incident["apps"]] == [
        ("coglossa", "failing", 2),
        ("corelata", "failing", 2),
    ]


def test_an_incident_stays_open_until_every_app_has_recovered():
    monitored = {"coglossa": at(30), "corelata": at(30)}
    recovery = [
        tick(48, app="coglossa", second=-2),
        tick(48, "failed", second=50),
        tick(53, app="coglossa", second=-2),
        tick(53, second=50),
    ]
    result = evaluate([*december_22(), *recovery], at(54), monitored)
    [incident] = result["incidents"]
    assert result["level"] == "critical" and incident["cleared"] is None
    assert [a["state"] for a in incident["apps"]] == ["clear", "recovering"]
    last = [tick(58, app="coglossa", second=-2), tick(58, second=50)]
    result = evaluate([*december_22(), *recovery, *last], at(59), monitored)
    [incident] = result["incidents"]
    assert result["level"] == "clear" and incident["cleared"] == "2026-12-22T22:58:50Z"


def test_the_level_is_the_open_incidents_even_after_its_worst_app_recovered():
    events = [tick(2), tick(12), tick(18, "failed"), tick(22)]
    events += [tick(m, app="coglossa") for m in (2, 17, 22)]
    events += [tick(m, "failed", app="coglossa") for m in (7, 12)]
    result = evaluate(events, at(23), BOTH)
    [incident] = result["incidents"]
    assert [a["state"] for a in incident["apps"]] == ["clear", "recovering"]
    assert incident["cleared"] is None
    assert result["level"] == incident["level"] == "critical"


def test_failures_on_different_dependencies_are_two_incidents():
    events = [
        tick(7, "failed", app="coglossa", dependency="coglossa-config"),
        tick(7, "failed", dependency="corelata-config"),
    ]
    assert len(evaluate(events, at(8), BOTH)["incidents"]) == 2


@pytest.mark.parametrize(("second_start", "count"), [(12, 1), (32, 2)])
def test_incidents_that_are_over_group_by_when_they_started(second_start, count):
    events = [tick(m, app=app) for m in (2, 22, 27, 37, 42, 47) for app in BOTH]
    events += [tick(m, app=app) for m in (12, 17) for app in BOTH if m != second_start]
    events += [tick(7, "failed", app="coglossa"), tick(second_start, "failed")]
    result = evaluate(events, at(48), BOTH)
    assert len(result["incidents"]) == count
    assert all(i["cleared"] for i in result["incidents"])


def test_only_monitored_apps_and_times_count():
    events = [tick(7, "failed", app="other"), tick(2, "failed"), tick(30, "failed"), tick(12)]
    assert evaluate(events, at(20), {"corelata": at(10)})["incidents"] == []


def test_unreadable_lines_are_counted_and_other_lines_skipped():
    good = json.dumps(tick(2))
    lines = [
        "Runner started",
        f"2026-12-22 22:02:00Z {good}",
        good[:40],
        json.dumps({**tick(2), "v": 2}),
        json.dumps({**tick(2), "outcome": "maybe"}),
        json.dumps({**tick(2), "ts": "2026-12-22T22:02:00"}),
        json.dumps({"event": "hosted_cron"}),
    ]
    events, unreadable = read_lines(lines)
    assert len(events) == 1 and unreadable == 5


def test_the_command_needs_each_app_with_its_start(capsys):
    for argv in ([], ["--app", "corelata"], ["--app", "corelata=soon"]):
        with pytest.raises(SystemExit):
            cron_rule.main([str(EXAMPLE), *argv])


def test_the_readme_example_prints_what_it_says(capsys):
    block = README.read_text(encoding="utf-8").split("<!-- cron-rule example -->")[1]
    command = block.split("```sh\n")[1].split("```")[0].replace("\\\n", " ")
    words = shlex.split(command)
    assert words[:3] == [
        "python",
        "deploy/hosted/modal/cron_rule.py",
        str(EXAMPLE.relative_to(HERE.parents[2])),
    ]
    cron_rule.main([str(EXAMPLE), *words[3:]])
    assert json.loads(capsys.readouterr().out) == json.loads(
        block.split("```json\n")[1].split("```")[0]
    )
