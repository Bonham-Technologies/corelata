"""CRL-138: what the analyst states about a source, through the API: set at upload or with
PATCH, carried verbatim into a run's report, labelled in its trace and kept by the run."""

import json
import uuid

from tests.conftest import PORT_TEXT, STATEMENT, complete_queued, project_with_source


async def _patch(api, pid, sid, **body):
    return await api.client.patch(f"/api/projects/{pid}/sources/{sid}", json=body)


async def test_patch_sets_clears_and_checks_the_statement(api):
    pid, sid = await project_with_source(api)
    [before] = (await api.client.get(f"/api/projects/{pid}/sources")).json()
    assert "stated" not in before  # nothing stated: the payload reads as before
    edited = await _patch(api, pid, sid, origin="Varna Daily", access="direct")
    assert edited.status_code == 200, edited.text
    assert edited.json() == {**before, "stated": {"origin": "Varna Daily", "access": "direct"}}
    again = await _patch(api, pid, sid, origin="", descriptor="open-source report")
    assert again.json()["stated"] == {"descriptor": "open-source report", "access": "direct"}
    [listed] = (await api.client.get(f"/api/projects/{pid}/sources")).json()
    assert listed == again.json()
    bad = await _patch(api, pid, sid, access="rumour")
    assert bad.status_code == 422 and "access 'rumour' is not in the lexicon" in bad.text
    long = await _patch(api, pid, sid, origin="x" * 501)
    assert long.status_code == 422
    assert (await _patch(api, pid, uuid.uuid4(), origin="x")).status_code == 404
    other = (await api.client.post("/api/projects", json={"name": "other"})).json()["id"]
    assert (await _patch(api, other, sid, origin="x")).status_code == 404
    cleared = await _patch(api, pid, sid, descriptor="", access="")
    assert cleared.json() == before


async def test_upload_takes_the_statement_as_form_fields(api):
    pid = (await api.client.post("/api/projects", json={"name": "p"})).json()["id"]

    async def upload(data: bytes, **form):
        return await api.client.post(
            f"/api/projects/{pid}/sources",
            files={"file": ("port.txt", data, "text/plain")},
            data=form,
        )

    refused = await upload(PORT_TEXT.encode(), descriptor="gossip")
    assert refused.status_code == 422 and "descriptor 'gossip'" in refused.text
    assert (await api.client.get(f"/api/projects/{pid}/sources")).json() == []
    added = await upload(PORT_TEXT.encode(), origin="Varna Daily", date_of_information="2026")
    assert added.status_code == 201, added.text
    assert added.json()[0]["stated"] == {"date_of_information": "2026", "origin": "Varna Daily"}
    again = await upload(PORT_TEXT.encode(), reliability_note="Checked.")
    assert again.status_code == 200 and again.json()[0]["stated"] == {
        "reliability_note": "Checked.",
        "date_of_information": "2026",
        "origin": "Varna Daily",
    }


async def test_a_run_carries_the_statement_and_keeps_it_after_an_edit(api):
    pid, sid = await project_with_source(api)
    await _patch(api, pid, sid, origin="Varna Daily", descriptor="open-source media article")
    started = await api.client.post(
        "/api/runs",
        json={"project_id": pid, "source_ids": [sid], "value_statement": STATEMENT},
    )
    assert started.status_code == 202, started.text
    run_id = started.json()["run_id"]
    await _patch(api, pid, sid, origin="Port press office")  # after queueing: not this run's
    assert await complete_queued(api) == 1
    report = json.loads((await api.client.get(f"/api/runs/{run_id}/exports/report.json")).content)
    [entry] = report["sources"]
    assert (entry["origin"], entry["descriptor"]) == ("Varna Daily", "open-source media article")
    summary = (await api.client.get(f"/api/runs/{run_id}/trace")).json()["summary"]
    assert summary["sources"][0]["stated"] == {
        "descriptor": "open-source media article",
        "origin": "Varna Daily",
    }
    trace = json.loads((await api.client.get(f"/api/runs/{run_id}/exports/trace.json")).content)
    drafting = next(s for s in trace["stages"] if s["stage"] == "drafting")
    assert {o["field"] for o in drafting["output"]["stated_overrides"]} == {
        "descriptor",
        "origin",
    }
    assert trace["sources"][0]["stated"]["origin"] == "Varna Daily"


async def test_a_handling_marking_is_stated_and_a_mix_is_refused_at_queueing(api):
    """CRL-169: a source's handling marking, by PATCH or as an upload's form field, checked
    against the pack's list; a run over a source with one and a source without is refused, the
    error naming the source without."""
    pid, sid = await project_with_source(api)
    bad = await _patch(api, pid, sid, handling_marking="SECRET")
    assert bad.status_code == 422 and "handling marking 'SECRET' is not in" in bad.text
    edited = await _patch(api, pid, sid, handling_marking="UNCLASSIFIED")
    assert edited.json()["stated"] == {"handling_marking": "UNCLASSIFIED"}
    added = await api.client.post(
        f"/api/projects/{pid}/sources",
        files={"file": ("rail.txt", b"Rail link opened in 2026.", "text/plain")},
        data={"origin": "Rail board"},
    )
    assert added.status_code == 201, added.text
    other = added.json()[0]["id"]
    refused = await api.client.post(
        "/api/runs",
        json={"project_id": pid, "source_ids": [sid, other], "value_statement": STATEMENT},
    )
    assert refused.status_code == 422
    assert "source rail.txt: no handling marking is stated" in refused.text
    again = await api.client.post(
        f"/api/projects/{pid}/sources",
        files={"file": ("rail.txt", b"Rail link opened in 2026.", "text/plain")},
        data={"handling_marking": "UNCLASSIFIED"},
    )
    assert again.status_code == 200
    assert again.json()[0]["stated"]["handling_marking"] == "UNCLASSIFIED"
    started = await api.client.post(
        "/api/runs",
        json={"project_id": pid, "source_ids": [sid, other], "value_statement": STATEMENT},
    )
    assert started.status_code == 202, started.text


async def test_a_stated_processing_reaches_the_exports_and_the_summary(api):
    """CRL-278: by PATCH or as an upload's form field; a transcript's summary also says what the
    engine recorded."""
    pid, sid = await project_with_source(api)
    long = await _patch(api, pid, sid, processing="x" * 501)
    assert long.status_code == 422
    edited = await _patch(api, pid, sid, processing="read aloud and typed up")
    assert edited.json()["stated"] == {"processing": "read aloud and typed up"}
    vtt = b"WEBVTT\n\n00:00.000 --> 00:02.000\nVarna port capacity rose.\n"
    added = await api.client.post(
        f"/api/projects/{pid}/sources",
        files={"file": ("call.vtt", vtt, "text/vtt")},
        data={"processing": "Whisper large-v3"},
    )
    assert added.status_code == 201, added.text
    call = added.json()[0]
    assert call["stated"] == {"processing": "Whisper large-v3"}
    started = await api.client.post(
        "/api/runs",
        json={"project_id": pid, "source_ids": [sid, call["id"]], "value_statement": STATEMENT},
    )
    assert started.status_code == 202, started.text
    run_id = started.json()["run_id"]
    assert await complete_queued(api) == 1
    summary = (await api.client.get(f"/api/runs/{run_id}/trace")).json()["summary"]
    assert "processing" not in summary["sources"][0]
    assert summary["sources"][1]["processing"] == "transcript"
    md = (await api.client.get(f"/api/runs/{run_id}/exports/report.md")).text
    assert "; processing: read aloud and typed up (sha256 " in md
    assert "; processing: Whisper large-v3 (sha256 " in md
