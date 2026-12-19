"""A local HTTPS server signed by a throwaway CA, for the TLS tests (CRL-276). Test-only: it needs
`trustme`, a dev dependency.

Every GET answers an OpenAI-style model list (`/models`, and Coglossa's `/api/health` reads only
the status), every POST an empty 200 (the worker kick). With `require_client_cert`, the server
refuses a client that presents no certificate signed by the same CA (mutual TLS)."""

import json
import ssl
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import trustme

MODELS = {"data": [{"id": "stub-model"}]}


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = json.dumps(MODELS).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        return  # quiet: a refused handshake is what several tests expect


class _Server(ThreadingHTTPServer):
    # a refused handshake fails in accept(), which serve_forever ignores (an OSError)
    daemon_threads = True
    block_on_close = True


@dataclass(frozen=True)
class HttpsStub:
    url: str  # https://localhost:<port>
    ip_url: str  # https://127.0.0.1:<port>: the certificate names only localhost
    ca_file: Path  # the CA's certificate, PEM
    client_cert: Path  # a client certificate the CA signed, PEM
    client_key: Path  # its unencrypted key, PEM
    client_both: Path  # the certificate and its key in one file


@contextmanager
def https_stub(directory: Path, *, require_client_cert: bool = False) -> Iterator[HttpsStub]:
    """Serve on 127.0.0.1 with a certificate for `localhost` until the block ends; the CA and
    the client's files are written to `directory`."""
    ca = trustme.CA()
    server_cert = ca.issue_cert("localhost")
    client = ca.issue_cert("corelata-client")
    stub_files = {
        "ca_file": directory / "site-ca.pem",
        "client_cert": directory / "client.crt",
        "client_key": directory / "client.key",
        "client_both": directory / "client-both.pem",
    }
    ca.cert_pem.write_to_path(stub_files["ca_file"])
    client.cert_chain_pems[0].write_to_path(stub_files["client_cert"])
    client.private_key_pem.write_to_path(stub_files["client_key"])
    client.private_key_and_cert_chain_pem.write_to_path(stub_files["client_both"])

    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    server_cert.configure_cert(ctx)
    if require_client_cert:
        ca.configure_trust(ctx)
        ctx.verify_mode = ssl.CERT_REQUIRED
    server = _Server(("127.0.0.1", 0), _Handler)
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
    thread.start()
    try:
        yield HttpsStub(
            url=f"https://localhost:{port}",
            ip_url=f"https://127.0.0.1:{port}",
            **stub_files,
        )
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
