"""M19 (spec §12.1): with worker.kick_url set, every job the API queues also kicks a worker."""

import ssl

import certifi
import pytest
import trustme
from corelata.worker.kick import KickingQueue

from tests.conftest import start_run


async def test_the_queue_kicks_a_worker_only_when_configured(make_api, monkeypatch):
    async with make_api() as plain:
        assert not isinstance(plain.app.state.ctx.queue, KickingQueue)
    monkeypatch.setenv("KICK_TOKEN", "t")
    # port 9 refuses at once: the kick fails, is logged, and the request is not held up
    worker = {"kick_url": "http://127.0.0.1:9/", "kick_token_env": "KICK_TOKEN"}
    async with make_api(worker=worker) as api:
        queue = api.app.state.ctx.queue
        assert isinstance(queue, KickingQueue) and queue.kicker.token == "t"
        assert queue.inner is api.queue
        run = await start_run(api)  # 202: the kick's failure never reaches the caller
        assert [j.kwargs for j in api.queue.jobs] == [{"run_id": run["run_id"]}]
        await queue.kicker.drain()
    assert queue.kicker._client.is_closed  # closed with the app


async def test_a_failed_start_closes_the_kicker(make_api, monkeypatch):
    import corelata_api.app as app_module

    built = []
    real = app_module.build_kicker

    def build(cfg, **kwargs):
        built.append(real(cfg, **kwargs))
        return built[-1]

    def broken(cfg):
        raise RuntimeError("storage down")

    monkeypatch.setattr(app_module, "build_kicker", build)
    monkeypatch.setattr(app_module, "build_storage", broken)
    worker = {"kick_url": "http://127.0.0.1:9/"}
    with pytest.raises(RuntimeError, match="storage down"):
        async with make_api(worker=worker):
            pass  # pragma: no cover
    assert len(built) == 1 and built[0]._client.is_closed


async def test_the_kick_and_coglossa_share_one_context_with_the_site_ca(
    make_api, monkeypatch, tmp_path
):
    """CRL-276: tls.ca_file reaches the kick and the Coglossa fetch, built once at start."""
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    ca_file = tmp_path / "site-ca.pem"
    trustme.CA().cert_pem.write_to_path(ca_file)
    base = ssl.create_default_context(cafile=certifi.where()).cert_store_stats()["x509_ca"]
    async with make_api(
        worker={"kick_url": "http://127.0.0.1:9/"},
        integrations={"coglossa": {"base_url": "https://coglossa.test"}},
        tls={"ca_file": str(ca_file)},
    ) as api:
        ctx = api.app.state.ctx
        verify = ctx.coglossa.verify
        assert isinstance(verify, ssl.SSLContext) and verify.verify_mode is ssl.CERT_REQUIRED
        assert verify.cert_store_stats()["x509_ca"] == base + 1  # the public CAs and the site's
        assert ctx.queue.kicker._client._transport._pool._ssl_context is verify


async def test_without_a_kick_or_coglossa_no_context_is_built(make_api, monkeypatch):
    import corelata_api.app as app_module

    def refuse(*args, **kwargs):  # pragma: no cover - the point is that it is not called
        raise AssertionError("no TLS context is needed")

    monkeypatch.setattr(app_module, "ssl_context", refuse)
    async with make_api() as api:
        assert api.app.state.ctx.coglossa is None
