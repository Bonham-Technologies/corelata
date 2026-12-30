"""CRL-319: who started each report, uploaded each source and last changed what is stated about
it, from the trusted header; absent without one, and never in a model request or the report."""

import io
import json

from corelata.testing.fake_backend import FakeBackend
from docx import Document

from tests.conftest import PORT_TEXT, STATEMENT, complete_queued, project_with_source, start_run
from tests.test_coglossa import COGLOSSA, _coglossa

SIGNED_IN = {"mode": "trusted_header"}


def _as(api, user: str) -> None:
    api.client.headers.update({"X-Remote-User": user})


async def _sources(api, pid: str) -> list[dict]:
    return (await api.client.get(f"/api/projects/{pid}/sources")).json()


async def _upload(api, pid: str, data: bytes = PORT_TEXT.encode(), **form):
    return await api.client.post(
        f"/api/projects/{pid}/sources",
        files={"file": ("port.txt", data, "text/plain")},
        data=form,
    )


async def _export(api, run_id: str, name: str) -> bytes:
    answer = await api.client.get(f"/api/runs/{run_id}/exports/{name}")
    assert answer.status_code == 200, answer.text
    return answer.content


async def test_a_run_and_its_sources_name_who_asked_for_them(make_api):
    async with make_api(auth=SIGNED_IN) as api:
        _as(api, "ana")
        pid, sid = await project_with_source(api)
        [source] = await _sources(api, pid)
        assert source["uploaded_by"] == "ana" and "stated_by" not in source
        _as(api, "ben")
        edited = await api.client.patch(
            f"/api/projects/{pid}/sources/{sid}", json={"origin": "Varna Daily"}
        )
        assert (edited.json()["uploaded_by"], edited.json()["stated_by"]) == ("ana", "ben")
        _as(api, "chi")
        body = {"project_id": pid, "source_ids": [sid], "value_statement": STATEMENT}
        started = await api.client.post("/api/runs", json=body)
        run_id = started.json()["run_id"]
        assert started.json()["started_by"] == "chi"
        # after queueing: the run keeps who had stated what it was queued with
        _as(api, "dee")
        await api.client.patch(f"/api/projects/{pid}/sources/{sid}", json={"origin": "The port"})
        assert await complete_queued(api) == 1
        assert (await api.client.get(f"/api/runs/{run_id}")).json()["started_by"] == "chi"
        [listed] = (await api.client.get(f"/api/runs?project_id={pid}")).json()["runs"]
        assert listed["started_by"] == "chi"
        trace = json.loads(await _export(api, run_id, "trace.json"))
        assert trace["started_by"] == "chi"
        assert (trace["sources"][0]["uploaded_by"], trace["sources"][0]["stated_by"]) == (
            "ana",
            "ben",
        )
        summary = (await api.client.get(f"/api/runs/{run_id}/trace")).json()["summary"]
        assert (summary["sources"][0]["uploaded_by"], summary["sources"][0]["stated_by"]) == (
            "ana",
            "ben",
        )
        assert (await _sources(api, pid))[0]["stated_by"] == "dee"


async def test_who_stated_a_source_changes_only_with_what_is_stated(make_api):
    async with make_api(auth=SIGNED_IN) as api:
        _as(api, "ana")
        pid = (await api.client.post("/api/projects", json={"name": "p"})).json()["id"]
        [added] = (await _upload(api, pid, origin="Varna Daily")).json()
        assert (added["uploaded_by"], added["stated_by"]) == ("ana", "ana")
        url = f"/api/projects/{pid}/sources/{added['id']}"
        _as(api, "ben")
        same = (await api.client.patch(url, json={"origin": "Varna Daily", "access": ""})).json()
        assert same["stated_by"] == "ana"  # the form was saved as it stood
        again = await _upload(api, pid)  # the file again, nothing stated
        assert again.status_code == 200
        assert (again.json()[0]["uploaded_by"], again.json()[0]["stated_by"]) == ("ana", "ana")
        restated = (await _upload(api, pid, access="direct")).json()[0]
        assert (restated["uploaded_by"], restated["stated_by"]) == ("ana", "ben")
        cleared = (await api.client.patch(url, json={"origin": "", "access": ""})).json()
        assert cleared["uploaded_by"] == "ana" and "stated_by" not in cleared


async def test_a_coglossa_import_names_who_fetched_it(make_api):
    transport, _ = _coglossa()
    async with make_api(auth=SIGNED_IN, integrations=COGLOSSA, coglossa_transport=transport) as api:
        _as(api, "ana")
        pid = (await api.client.post("/api/projects", json={"name": "p"})).json()["id"]
        added = await api.client.post(
            f"/api/projects/{pid}/sources/from-coglossa", json={"run_id": "run-42"}
        )
        assert [s["uploaded_by"] for s in added.json()] == ["ana", "ana"]  # and its guide


async def test_mine_lists_the_callers_runs_page_by_page(make_api):
    async with make_api(auth=SIGNED_IN) as api:
        _as(api, "ana")
        pid, sid = await project_with_source(api)
        body = {"project_id": pid, "source_ids": [sid], "value_statement": STATEMENT}
        ids: dict[str, list[str]] = {"ana": [], "ben": []}
        for user in ("ana", "ben", "ana", "ben", "ana"):
            _as(api, user)
            ids[user].insert(0, (await api.client.post("/api/runs", json=body)).json()["run_id"])

        async def page(**params) -> dict:
            answer = await api.client.get("/api/runs", params={"project_id": pid, **params})
            assert answer.status_code == 200, answer.text
            return answer.json()

        assert len((await page())["runs"]) == 5
        first = await page(mine=True, limit=2)
        assert [r["run_id"] for r in first["runs"]] == ids["ana"][:2]
        rest = await page(mine=True, limit=2, before=first["next_before"])
        assert [r["run_id"] for r in rest["runs"]] == ids["ana"][2:]
        assert rest["next_before"] is None
        _as(api, "chi")
        assert await page(mine=True) == {"runs": [], "next_before": None}


async def test_a_returns_revision_was_started_by_the_reviewer(make_api):
    async with make_api(auth=SIGNED_IN) as api:
        _as(api, "ana")
        run_id = (await start_run(api))["run_id"]
        await complete_queued(api)
        _as(api, "ben")
        returned = await api.client.post(
            f"/api/runs/{run_id}/review", json={"action": "return", "note": "Tighten it."}
        )
        assert returned.json()["child"]["started_by"] == "ben"
        assert (await api.client.get(f"/api/runs/{run_id}")).json()["started_by"] == "ana"


async def test_without_sign_in_nobody_is_named_and_mine_is_refused(api):
    api.client.headers.update({"X-Remote-User": "ana"})  # nobody vouches for it
    pid, sid = await project_with_source(api)
    await api.client.patch(f"/api/projects/{pid}/sources/{sid}", json={"origin": "Varna Daily"})
    [source] = await _sources(api, pid)
    assert source["stated"] == {"origin": "Varna Daily"}
    body = {"project_id": pid, "source_ids": [sid], "value_statement": STATEMENT}
    run = (await api.client.post("/api/runs", json=body)).json()
    await complete_queued(api)
    summary = (await api.client.get(f"/api/runs/{run['run_id']}/trace")).json()["summary"]
    [listed] = (await api.client.get(f"/api/runs?project_id={pid}")).json()["runs"]
    trace = json.loads(await _export(api, run["run_id"], "trace.json"))
    for answer in (source, run, listed, trace, trace["sources"][0], summary["sources"][0]):
        assert not {"started_by", "uploaded_by", "stated_by"} & set(answer)
    refused = await api.client.get("/api/runs", params={"project_id": pid, "mine": True})
    assert refused.status_code == 422 and "nobody is signed in" in refused.text


async def _delivered(api, project: str) -> tuple[list[str], dict[str, int], dict[str, bytes]]:
    """What a run sends its models, its prompts' versions and the reports it delivers."""
    pid, sid = await project_with_source(api, project)
    await api.client.patch(f"/api/projects/{pid}/sources/{sid}", json={"origin": "Varna Daily"})
    body = {"project_id": pid, "source_ids": [sid], "value_statement": STATEMENT}
    run_id = (await api.client.post("/api/runs", json=body)).json()["run_id"]
    backend = FakeBackend(name="fake")
    assert await complete_queued(api, backend=backend) == 1
    trace = json.loads(await _export(api, run_id, "trace.json"))
    names = ("report.html", "report.docx", "report.json", "report.md")
    files = {name: await _export(api, run_id, name) for name in names}
    sent = [json.dumps([m.model_dump() for m in r.messages]) for r in backend.requests]
    return sorted(sent), trace["prompt_versions"], files


async def test_the_names_reach_no_model_and_no_delivered_report(make_api):
    async with make_api() as api:
        plain, versions, _ = await _delivered(api, "p")
    async with make_api(auth=SIGNED_IN) as api:
        _as(api, "zebulon.quist")
        named, named_versions, files = await _delivered(api, "q")
    assert plain and named == plain and named_versions == versions
    document = Document(io.BytesIO(files["report.docx"]))
    text = "\n".join(p.text for p in document.paragraphs) + str(document.core_properties.author)
    texts = [body.decode() for name, body in files.items() if name != "report.docx"]
    for body in (*texts, text):
        assert "zebulon" not in body


async def test_a_check_of_an_edited_report_keeps_who_had_stated_its_sources(make_api):
    async with make_api(auth=SIGNED_IN) as api:
        _as(api, "ana")
        pid, sid = await project_with_source(api)
        url = f"/api/projects/{pid}/sources/{sid}"
        await api.client.patch(url, json={"origin": "Varna Daily"})
        body = {"project_id": pid, "source_ids": [sid], "value_statement": STATEMENT}
        delivered = (await api.client.post("/api/runs", json=body)).json()["run_id"]
        await complete_queued(api)
        report = await _upload(api, pid, await _export(api, delivered, "report.md"))
        _as(api, "zebulon.quist")
        await api.client.patch(url, json={"origin": "The port"})
        check = {
            "project_id": pid,
            "kind": "check",
            "report_source_id": report.json()[0]["id"],
            "derived_from_run_id": delivered,
        }
        started = await api.client.post("/api/runs", json=check)
        assert started.status_code == 202, started.text
        assert started.json()["started_by"] == "zebulon.quist"
        await complete_queued(api)
        trace = json.loads(await _export(api, started.json()["run_id"], "trace.json"))
        assert trace["sources"][0]["stated"] == {"origin": "Varna Daily"}
        assert trace["sources"][0]["stated_by"] == "ana"
        sheet = await _export(api, started.json()["run_id"], "findings.csv")  # a check's own file
        assert b"zebulon" not in sheet
