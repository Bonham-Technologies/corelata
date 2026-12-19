"""CRL-276: the site's own CA, a backend's own CA and mutual TLS, against a local HTTPS stub
signed by a throwaway CA."""

import ssl

import certifi
import httpx
import pytest
import trustme
import yaml
from cryptography.hazmat.primitives import serialization

from corelata.config import ConfigError, StructuredOutput, load_config
from corelata.llm.openai_compat import OpenAICompatBackend
from corelata.llm.registry import build_backends
from corelata.llm.types import (
    BackendError,
    ChatMessage,
    ChatRequest,
    PermanentBackendError,
    TransientBackendError,
)
from corelata.testing.https_stub import MODELS, https_stub
from corelata.tls import (
    TlsFileError,
    client_cert_refused,
    ssl_context,
    trust_failure,
    trust_hint,
)

TIMEOUT_S = 5.0


@pytest.fixture(autouse=True)
def _no_environment_cas(monkeypatch):
    """The CAs the environment names would decide what is trusted (a cloud session names a
    proxy's): each test sets what it needs."""
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)


@pytest.fixture
def stub(tmp_path):
    with https_stub(tmp_path) as s:
        yield s


@pytest.fixture
def mtls_stub(tmp_path):
    with https_stub(tmp_path, require_client_cert=True) as s:
        yield s


def _write(tmp_path, url, *, tls=None, **backend):
    data = {
        "backends": {"site": {"base_url": f"{url}/v1", "timeout_s": TIMEOUT_S, **backend}},
        "models": {"stub-model": {"backend": "site", "context_window": 4096}},
        "roles": {r: {"model": "stub-model"} for r in ("gate", "writer", "conveyor", "auditor")},
        "storage": {"path": str(tmp_path / "files")},
    }
    if tls is not None:
        data["tls"] = tls
    path = tmp_path / "corelata.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


async def _list_models(path):
    cfg, _ = load_config(path)
    backend = build_backends(cfg)["site"]
    try:
        return await backend.list_models()
    finally:
        await backend.aclose()


# --- the model client ---------------------------------------------------------------------------


async def test_without_the_site_ca_the_call_fails_as_untrusted(tmp_path, stub):
    with pytest.raises(PermanentBackendError) as e:
        await _list_models(_write(tmp_path, stub.url))
    assert str(e.value) == (
        f"site: certificate not trusted: set tls.ca_file or backends.site.ca_file ({stub.url}/v1)"
    )
    assert trust_failure(e.value) == "untrusted"


async def test_tls_ca_file_makes_the_call_pass(tmp_path, stub):
    path = _write(tmp_path, stub.url, tls={"ca_file": stub.ca_file.name})  # relative: config dir
    assert await _list_models(path) == ["stub-model"]


async def test_a_backends_own_ca_file_makes_the_call_pass(tmp_path, stub):
    path = _write(tmp_path, stub.url, ca_file=str(stub.ca_file))
    assert await _list_models(path) == ["stub-model"]


async def test_ssl_cert_file_is_still_honoured(tmp_path, stub, monkeypatch):
    monkeypatch.setenv("SSL_CERT_FILE", str(stub.ca_file))  # what httpx read before CRL-276
    assert await _list_models(_write(tmp_path, stub.url)) == ["stub-model"]


async def test_a_certificate_for_another_host_says_so(tmp_path, stub):
    path = _write(tmp_path, stub.ip_url, tls={"ca_file": str(stub.ca_file)})
    with pytest.raises(PermanentBackendError, match="does not match the host") as e:
        await _list_models(path)
    assert stub.ip_url in str(e.value)
    assert trust_failure(e.value) == "hostname"


async def test_a_streamed_call_to_an_untrusted_server_is_permanent(stub):
    backend = OpenAICompatBackend("site", f"{stub.url}/v1", stream=True, timeout_s=TIMEOUT_S)
    request = ChatRequest(
        model="stub-model",
        messages=[ChatMessage(role="user", content="hi")],
        schema_name="none",
        json_schema={},
        structured_output=StructuredOutput.NONE,
    )
    try:
        with pytest.raises(PermanentBackendError, match="certificate not trusted"):
            await backend.chat(request)
    finally:
        await backend.aclose()


async def test_a_server_that_is_down_is_still_transient():
    backend = OpenAICompatBackend("site", "https://127.0.0.1:9/v1", timeout_s=TIMEOUT_S)
    try:
        with pytest.raises(TransientBackendError, match="model server unreachable"):
            await backend.list_models()
    finally:
        await backend.aclose()


# --- mutual TLS ---------------------------------------------------------------------------------


async def test_mtls_refuses_a_client_without_a_certificate(tmp_path, mtls_stub):
    path = _write(tmp_path, mtls_stub.url, tls={"ca_file": str(mtls_stub.ca_file)})
    # TLS 1.3 ends the handshake on the client's side first: the server's alert comes at the
    # first read, or the connection is already gone, whichever the timing gives
    with pytest.raises(BackendError):
        await _list_models(path)


def _alert(reason: str) -> ssl.SSLError:
    e = ssl.SSLError(1, f"[SSL: {reason}] tls alert")
    e.reason = reason
    return e


def _raising(error: Exception) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        raise error

    return httpx.MockTransport(handler)


@pytest.mark.parametrize("stream", [False, True])
async def test_a_refused_client_certificate_says_what_to_set(stream):
    """The server's alert at the first read arrives as a bare ssl.SSLError, which httpx does not
    wrap; it is permanent and names the settings."""
    backend = OpenAICompatBackend(
        "site",
        "https://m/v1",
        stream=stream,
        transport=_raising(_alert("TLSV13_ALERT_CERTIFICATE_REQUIRED")),
    )
    request = ChatRequest(
        model="stub-model",
        messages=[ChatMessage(role="user", content="hi")],
        schema_name="none",
        json_schema={},
        structured_output=StructuredOutput.NONE,
    )
    try:
        with pytest.raises(PermanentBackendError) as e:
            await backend.chat(request)
    finally:
        await backend.aclose()
    assert str(e.value) == (
        "site: the server refused the connection for want of a client certificate it accepts "
        "(https://m/v1): set backends.site.client_cert and client_key"
    )


async def test_another_tls_error_is_transient():
    backend = OpenAICompatBackend(
        "site", "https://m/v1", transport=_raising(_alert("DECRYPTION_FAILED_OR_BAD_RECORD_MAC"))
    )
    try:
        with pytest.raises(TransientBackendError, match="^site: SSLError: "):
            await backend.list_models()
    finally:
        await backend.aclose()


def test_client_cert_refused():
    assert client_cert_refused(_alert("TLSV13_ALERT_CERTIFICATE_REQUIRED"))
    assert client_cert_refused(_alert("SSLV3_ALERT_BAD_CERTIFICATE"))
    assert client_cert_refused(_alert("TLSV1_ALERT_UNKNOWN_CA"))
    wrapped = httpx.ReadError("broken")
    wrapped.__cause__ = _alert("SSLV3_ALERT_CERTIFICATE_UNKNOWN")
    assert client_cert_refused(wrapped)
    assert not client_cert_refused(_alert("SSLV3_ALERT_HANDSHAKE_FAILURE"))
    assert not client_cert_refused(ssl.SSLError(1, "no reason"))
    assert not client_cert_refused(_verify_error(20))  # our check of theirs: trust_failure's
    assert not client_cert_refused(httpx.ConnectError("refused"))


async def test_mtls_accepts_a_client_certificate_and_key(tmp_path, mtls_stub):
    path = _write(
        tmp_path,
        mtls_stub.url,
        tls={"ca_file": str(mtls_stub.ca_file)},
        client_cert=str(mtls_stub.client_cert),
        client_key=str(mtls_stub.client_key),
    )
    assert await _list_models(path) == ["stub-model"]


async def test_mtls_accepts_one_file_holding_certificate_and_key(tmp_path, mtls_stub):
    path = _write(
        tmp_path,
        mtls_stub.url,
        ca_file=str(mtls_stub.ca_file),
        client_cert=str(mtls_stub.client_both),
    )
    assert await _list_models(path) == ["stub-model"]


# --- the context --------------------------------------------------------------------------------


def _ca_count(ctx: ssl.SSLContext) -> int:
    return ctx.cert_store_stats()["x509_ca"]


def test_the_public_cas_are_always_loaded():
    public = ssl.create_default_context(cafile=certifi.where())
    ctx = ssl_context()
    assert _ca_count(public) > 0
    assert _ca_count(ctx) == _ca_count(public)
    assert ctx.verify_mode is ssl.CERT_REQUIRED and ctx.check_hostname


def test_the_context_refuses_tls_before_1_2():
    ctx = ssl_context()
    assert ctx.minimum_version >= ssl.TLSVersion.TLSv1_2
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname


def test_the_site_ca_and_the_backends_ca_are_added_to_the_public_ones(tmp_path):
    files = []
    for name in ("one.pem", "two.pem"):
        trustme.CA().cert_pem.write_to_path(tmp_path / name)
        files.append(tmp_path / name)
    base = _ca_count(ssl_context())
    assert _ca_count(ssl_context(files[0])) == base + 1
    assert _ca_count(ssl_context(files[0], files[1], backend="site")) == base + 2


def test_ssl_cert_file_and_dir_are_read(tmp_path, monkeypatch):
    trustme.CA().cert_pem.write_to_path(tmp_path / "env.pem")
    base = _ca_count(ssl_context())
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "env.pem"))
    monkeypatch.setenv("SSL_CERT_DIR", str(tmp_path))  # read lazily, at each handshake
    assert _ca_count(ssl_context()) == base + 1


def test_an_unreadable_ssl_cert_file_is_named(tmp_path, monkeypatch):
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "gone.pem"))
    with pytest.raises(TlsFileError, match=r"^SSL_CERT_FILE: cannot read .*gone\.pem"):
        ssl_context()


def test_file_errors_name_the_setting_and_the_file(tmp_path):
    junk = tmp_path / "junk.pem"
    junk.write_text("not a certificate\n", encoding="utf-8")
    with pytest.raises(TlsFileError, match=r"^tls\.ca_file: cannot read .*missing\.pem \("):
        ssl_context(tmp_path / "missing.pem")
    with pytest.raises(TlsFileError, match=r"^backends\.m\.ca_file: cannot read"):
        ssl_context(ca_file=tmp_path, backend="m")  # a directory
    with pytest.raises(TlsFileError, match=r"^ca_file: .*junk\.pem holds no PEM certificate"):
        ssl_context(ca_file=junk)


def _client_files(tmp_path):
    leaf = trustme.CA().issue_cert("client")
    cert, key = tmp_path / "c.crt", tmp_path / "c.key"
    leaf.cert_chain_pems[0].write_to_path(cert)
    leaf.private_key_pem.write_to_path(key)
    return leaf, cert, key


def test_client_certificate_errors(tmp_path):
    leaf, cert, key = _client_files(tmp_path)
    assert ssl_context(client_cert=cert, client_key=key, backend="m") is not None
    other = tmp_path / "other.key"
    trustme.CA().issue_cert("x").private_key_pem.write_to_path(other)
    with pytest.raises(TlsFileError, match=r"^backends\.m\.client_cert: .* matching") as e:
        ssl_context(client_cert=cert, client_key=other, backend="m")
    assert "PRIVATE KEY" not in str(e.value)
    with pytest.raises(TlsFileError, match=r"^backends\.m\.client_key: cannot read"):
        ssl_context(client_cert=cert, client_key=tmp_path / "gone.key", backend="m")
    with pytest.raises(TlsFileError, match=r"^backends\.m\.client_cert: cannot read"):
        ssl_context(client_cert=tmp_path / "gone.crt", client_key=key, backend="m")
    with pytest.raises(TlsFileError, match=r"^backends\.m\.client_cert: .*c\.crt must hold"):
        ssl_context(client_cert=cert, backend="m")  # no key in the file, none given


def test_an_encrypted_client_key_is_refused_without_a_prompt(tmp_path):
    leaf, cert, _ = _client_files(tmp_path)
    key = serialization.load_pem_private_key(leaf.private_key_pem.bytes(), None)
    encrypted = tmp_path / "enc.key"
    encrypted.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.BestAvailableEncryption(b"secret"),
        )
    )
    with pytest.raises(TlsFileError, match=r"^backends\.m\.client_key: .*enc\.key is encrypted"):
        ssl_context(client_cert=cert, client_key=encrypted, backend="m")


# --- trust_failure ------------------------------------------------------------------------------


def _verify_error(code: int) -> ssl.SSLCertVerificationError:
    e = ssl.SSLCertVerificationError("certificate verify failed")
    e.verify_code = code
    e.verify_message = "test"
    return e


def test_trust_failure_walks_the_cause_and_the_context():
    try:
        try:
            raise _verify_error(20)  # unable to get local issuer certificate
        except ssl.SSLError:
            raise httpx.ConnectError("boom")  # noqa: B904 - the implicit context is the point
    except httpx.ConnectError as e:
        assert trust_failure(e) == "untrusted"
    wrapped = RuntimeError("outer")
    wrapped.__cause__ = _verify_error(64)  # an IP address the certificate does not name
    assert trust_failure(wrapped) == "hostname"
    assert trust_failure(httpx.ConnectError("refused")) is None
    looped = ValueError("a")
    looped.__context__ = ValueError("b")
    looped.__context__.__context__ = looped
    assert trust_failure(looped) is None


def test_trust_hint():
    assert trust_hint("untrusted", "https://m", "tls.ca_file") == (
        "certificate not trusted: set tls.ca_file (https://m)"
    )
    assert "does not match the host (https://m)" in trust_hint("hostname", "https://m", "x")


# --- the config ---------------------------------------------------------------------------------


def test_an_unreadable_backend_file_stops_the_backend(make_config, tmp_path):
    cfg = make_config(
        backends={"fake": {"base_url": "https://x/v1", "ca_file": str(tmp_path / "nope.pem")}}
    )
    with pytest.raises(ConfigError, match=r"^backends\.fake\.ca_file: cannot read"):
        build_backends(cfg)


def test_the_stub_serves_models_and_kicks(stub):
    verify = ssl_context(stub.ca_file)
    with httpx.Client(verify=verify, timeout=TIMEOUT_S) as client:
        assert client.get(f"{stub.url}/v1/models").json() == MODELS
        assert client.post(stub.url, content=b"{}").status_code == 200
