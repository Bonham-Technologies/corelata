"""CRL-317: a check of new sources against the project's accepted reports, and the update run it
leads to, through the API."""

import uuid

import pytest

from tests.conftest import (
    STATEMENT,
    Api,
    complete_queued,
    project_with_source,
    start_run,
)

ON = {"prior_judgments": {"max_reports": 3}}
NEWS = "Varna port traffic halved after the CONTRADICTS strike.\n\nWeather was mild."


@pytest.fixture
async def on(make_api):
    async with make_api(pipeline=ON) as opened:
        yield opened


async def _upload(api: Api, pid: str, text: str = NEWS, name: str = "news.txt") -> str:
    files = {"file": (name, text.encode("utf-8"), "text/plain")}
    response = await api.client.post(f"/api/projects/{pid}/sources", files=files)
    assert response.status_code == 201, response.text
    return response.json()[0]["id"]


async def _accepted(api: Api) -> dict:
    run = await start_run(api)
    assert await complete_queued(api) == 1
    review = await api.client.post(f"/api/runs/{run['run_id']}/review", json={"action": "accept"})
    assert review.status_code == 200, review.text
    return run


async def _check(api: Api, pid: str, *source_ids: str, expected: int = 202, **more) -> dict:
    body = {"project_id": pid, "source_ids": list(source_ids), "kind": "changes", **more}
    response = await api.client.post("/api/discoveries", json=body)
    assert response.status_code == expected, response.text
    return response.json()


async def test_new_sources_are_checked_and_the_update_run_keeps_the_check(on):
    run = await _accepted(on)
    run_id, pid = run["run_id"], run["project_id"]
    assert (await on.client.get(f"/api/runs/{run_id}/changes")).json() is None  # not checked yet
    sid = await _upload(on, pid)
    started = await _check(on, pid, sid)
    assert started["kind"] == "changes" and started["state"] == "created"
    assert (await on.client.get(f"/api/runs/{run_id}/changes")).json() is None  # nor finished
    assert await complete_queued(on) == 1
    check_id = started["discovery_id"]
    view = (await on.client.get(f"/api/discoveries/{check_id}")).json()
    assert view["state"] == "completed", view["error"]
    [report] = view["reports"]
    [found] = view["changes"]
    assert report["run_id"] == found["run_id"] == run_id
    assert (found["judgment"], found["effect"]) == (1, "contradicts")
    assert found["passages"][0]["text"] == "Varna port traffic halved after the CONTRADICTS strike."
    listed = (await on.client.get("/api/runs", params={"project_id": pid})).json()["runs"]
    assert [r["run_id"] for r in listed] == [run_id]  # it started no run

    beside = (await on.client.get(f"/api/runs/{run_id}/changes")).json()
    assert beside["check_id"] == check_id and beside["findings"] == view["changes"]
    assert [s["source_id"] for s in beside["sources"]] == [sid]

    [first, *_] = (await on.client.get(f"/api/projects/{pid}/sources")).json()
    body = {
        "project_id": pid,
        "source_ids": [first["id"]],
        "value_statement": STATEMENT,
        "change_check_id": check_id,
    }
    refused = await on.client.post("/api/runs", json=body)
    assert refused.status_code == 422 and "news.txt" in refused.json()["detail"]
    body["source_ids"].append(sid)
    update = await on.client.post("/api/runs", json=body)
    assert update.status_code == 202, update.text
    assert await complete_queued(on) == 1
    update_id = update.json()["run_id"]
    summary = (await on.client.get(f"/api/runs/{update_id}/trace")).json()["summary"]
    assert summary["change_check"] == beside  # one accepted report, so the same findings
    exported = await on.client.get(f"/api/runs/{update_id}/exports/trace.json")
    kept = exported.json()["change_check"]
    assert len(kept["llm_calls"]) == 1 and kept["check_id"] == check_id
    earlier = (await on.client.get(f"/api/runs/{run_id}/trace")).json()["summary"]
    assert "change_check" not in earlier


async def test_a_project_says_when_new_sources_can_be_checked(on):
    pid, _ = await project_with_source(on, "empty")
    assert "change_check" not in (await on.client.get(f"/api/projects/{pid}")).json()
    run = await _accepted(on)
    [other, view] = sorted(
        (await on.client.get("/api/projects")).json(), key=lambda p: p["name"] == "p"
    )
    assert view["id"] == run["project_id"] and view["change_check"] is True
    assert "change_check" not in other and "reports_accepted" not in view


async def test_a_check_is_refused_without_an_accepted_report_or_when_off(on, api):
    pid, sid = await project_with_source(on, "none")
    refused = await _check(on, pid, sid, expected=422)
    assert refused["detail"] == "the project has no accepted report to check against"
    hinted = await _check(on, pid, sid, expected=422, audience_hint="ministers")
    assert "audience_hint" in hinted["detail"]
    # the default configuration reads no accepted report
    run = await _accepted(api)
    pid = run["project_id"]
    assert "change_check" not in (await api.client.get(f"/api/projects/{pid}")).json()
    sid = await _upload(api, pid)
    refused = await _check(api, pid, sid, expected=422)
    assert "pipeline.prior_judgments.max_reports is 0" in refused["detail"]


async def test_an_update_names_a_completed_check_of_its_own_project(on):
    run = await _accepted(on)
    pid = run["project_id"]
    sid = await _upload(on, pid)
    pending = (await _check(on, pid, sid))["discovery_id"]
    body = {"project_id": pid, "source_ids": [sid], "value_statement": STATEMENT}

    async def start(**more):
        return await on.client.post("/api/runs", json={**body, **more})

    refused = await start(change_check_id=pending)
    assert refused.status_code == 422
    assert "is not a completed check of new sources" in refused.json()["detail"]
    unknown = str(uuid.uuid4())
    missing = await start(change_check_id=unknown)
    assert missing.status_code == 404
    assert missing.json()["detail"] == f"discovery {unknown} not found"
    other, source = await project_with_source(on, "other")
    refused = await start(project_id=other, source_ids=[source], change_check_id=pending)
    assert refused.status_code == 422
    assert "belongs to another project" in refused.json()["detail"]


async def test_a_statement_discovery_answers_as_before(on):
    """Criterion 7: a request that names no kind gets the view it always got."""
    pid, sid = await project_with_source(on)
    started = await on.client.post(
        "/api/discoveries", json={"project_id": pid, "source_ids": [sid]}
    )
    assert not {"kind", "reports", "changes"} & set(started.json())
