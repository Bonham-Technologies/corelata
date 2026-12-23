"""CRL-295: uploads are parsed `api.parse_slots` at a time in threads of their own, so slow ones
(OCR) never hold up the other work the API does off the event loop."""

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from corelata import service

from tests.conftest import coglossa_export, complete_queued, start_run

BUSY = "the server is busy reading other files; try again in a minute"


class _SlowIngestor:
    """`read_source` that waits for `release` on files named slow*."""

    def __init__(self, monkeypatch) -> None:
        self.started = threading.Semaphore(0)
        self.release = threading.Event()
        self._read = service.read_source
        monkeypatch.setattr(service, "read_source", self)

    def __call__(self, source_id, path, **kwargs):
        if path.name.startswith("slow"):
            self.started.release()
            assert self.release.wait(60)
        return self._read(source_id, path, **kwargs)

    async def wait_started(self, n: int) -> None:
        for _ in range(n):
            while not self.started.acquire(blocking=False):
                await asyncio.sleep(0.005)


@pytest.fixture
def slow(monkeypatch):
    ingestor = _SlowIngestor(monkeypatch)
    yield ingestor
    ingestor.release.set()


def _upload(api, pid: str, name: str, text: str | None = None):
    files = {"file": (name, (text or f"Text of {name}.").encode(), "text/plain")}
    return api.client.post(f"/api/projects/{pid}/sources", files=files)


async def test_slow_uploads_hold_up_no_other_work_and_the_next_is_told_to_come_back(make_api, slow):
    settings = {"parse_slots": 2, "parse_wait_s": 0.5, "progress_poll_s": 0.02}
    async with make_api(api=settings) as api:
        run = await start_run(api)
        assert await complete_queued(api) == 1
        pid = run["project_id"]
        # as many default threads as there are slots: on shared threads the uploads would take all
        shared = ThreadPoolExecutor(2)
        asyncio.get_running_loop().set_default_executor(shared)
        reading = [asyncio.create_task(_upload(api, pid, f"slow{n}.txt")) for n in range(2)]
        await asyncio.wait_for(slow.wait_started(2), 20)

        async with asyncio.timeout(20):
            assert (await api.client.get("/api/packs")).status_code == 200
            report = await api.client.get(
                f"/api/runs/{run['run_id']}/report",
                params={"format": "html", "with_claim_ids": "true"},  # re-rendered, not stored
            )
            assert report.status_code == 200
            busy = await _upload(api, pid, "next.txt")
        assert busy.status_code == 503
        assert busy.json() == {"detail": BUSY}
        assert busy.headers["Retry-After"] == "1"
        assert not list(api.storage_root.rglob("next.txt"))  # nothing of it is kept

        slow.release.set()
        assert [(await r).status_code for r in reading] == [201, 201]
        assert (await _upload(api, pid, "next.txt")).status_code == 201
        listed = (await api.client.get(f"/api/projects/{pid}/sources")).json()
        assert sorted(s["name"] for s in listed) == [
            "next.txt",
            "port.txt",
            "slow0.txt",
            "slow1.txt",
        ]


async def test_an_upload_waits_for_a_slot_that_comes_free_in_time(make_api, slow):
    async with make_api(api={"parse_slots": 1, "progress_poll_s": 0.02}) as api:
        pid = (await api.client.post("/api/projects", json={"name": "p"})).json()["id"]
        first = asyncio.create_task(_upload(api, pid, "slow.txt"))
        await asyncio.wait_for(slow.wait_started(1), 20)
        second = asyncio.create_task(_upload(api, pid, "next.txt"))
        await asyncio.sleep(0.05)
        assert not second.done()
        slow.release.set()
        assert ((await first).status_code, (await second).status_code) == (201, 201)


async def test_a_coglossa_import_waits_for_the_same_slots(make_api, slow):
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=coglossa_export()))
    async with make_api(
        api={"parse_slots": 1, "parse_wait_s": 0.5, "progress_poll_s": 0.02},
        integrations={"coglossa": {"base_url": "http://coglossa.test"}},
        coglossa_transport=transport,
    ) as api:
        pid = (await api.client.post("/api/projects", json={"name": "p"})).json()["id"]
        first = asyncio.create_task(_upload(api, pid, "slow.txt"))
        await asyncio.wait_for(slow.wait_started(1), 20)
        url = f"/api/projects/{pid}/sources/from-coglossa"
        busy = await api.client.post(url, json={"run_id": "run-42"})
        assert (busy.status_code, busy.json()) == (503, {"detail": BUSY})
        slow.release.set()
        assert (await first).status_code == 201
        assert (await api.client.post(url, json={"run_id": "run-42"})).status_code == 201
