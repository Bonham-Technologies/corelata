"""TLS for Corelata's own HTTPS calls (CRL-276): the model servers, Coglossa and the worker kick.

Every context verifies the server's certificate; no setting turns that off. It trusts the public
CAs (certifi, which httpx trusted by default), the files `SSL_CERT_FILE` and `SSL_CERT_DIR` name
when they are set (which httpx read before), the site's own CA (`tls.ca_file`) and a backend's
own CA (`backends.<name>.ca_file`). A backend may also present a client certificate
(`client_cert` and `client_key`) to a server that asks for one (mutual TLS)."""

import os
import ssl
from pathlib import Path
from typing import Literal

import certifi


class TlsFileError(ValueError):
    """A CA, certificate or key file that cannot be used. The message names the setting and the
    file, never what the file holds."""


class _EncryptedKey(Exception):
    """Raised by the password callback: Corelata never asks for a key's password."""


def _no_password() -> bytes:
    # a callback, so OpenSSL never prompts on a terminal for an encrypted key's password
    raise _EncryptedKey


def _readable(setting: str, path: Path) -> None:
    try:
        path.open("rb").close()
    except OSError as e:
        raise TlsFileError(f"{setting}: cannot read {path} ({e.strerror or e})") from None


def _load_ca(ctx: ssl.SSLContext, setting: str, path: Path) -> None:
    _readable(setting, path)
    try:
        ctx.load_verify_locations(cafile=path)
    except ssl.SSLError:
        raise TlsFileError(
            f"{setting}: {path} holds no PEM certificate (-----BEGIN CERTIFICATE-----)"
        ) from None


def _load_client(ctx: ssl.SSLContext, prefix: str, cert: Path, key: Path | None) -> None:
    _readable(f"{prefix}client_cert", cert)
    if key is not None:
        _readable(f"{prefix}client_key", key)
    shown = f"{cert} and {key}" if key is not None else str(cert)
    try:
        ctx.load_cert_chain(cert, key, password=_no_password)
    except _EncryptedKey:
        raise TlsFileError(
            f"{prefix}client_key: the key in {key or cert} is encrypted; Corelata reads only an "
            "unencrypted key (protect it with file permissions instead)"
        ) from None
    except ssl.SSLError:
        raise TlsFileError(
            f"{prefix}client_cert: {shown} must hold a PEM certificate and its matching "
            "unencrypted private key"
        ) from None


def ssl_context(
    site_ca: Path | None = None,
    ca_file: Path | None = None,
    client_cert: Path | None = None,
    client_key: Path | None = None,
    *,
    backend: str | None = None,
) -> ssl.SSLContext:
    """A verifying context for one destination. `backend` names the backend whose `ca_file`,
    `client_cert` and `client_key` these are, for the messages; raises TlsFileError for a file
    that cannot be read or used."""
    ctx = ssl.create_default_context(cafile=certifi.where())
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    if env_file := os.environ.get("SSL_CERT_FILE"):
        _load_ca(ctx, "SSL_CERT_FILE", Path(env_file))
    if env_dir := os.environ.get("SSL_CERT_DIR"):
        ctx.load_verify_locations(capath=env_dir)  # read lazily, at each handshake
    prefix = f"backends.{backend}." if backend is not None else ""
    if site_ca is not None:
        _load_ca(ctx, "tls.ca_file", site_ca)
    if ca_file is not None:
        _load_ca(ctx, f"{prefix}ca_file", ca_file)
    if client_cert is not None:
        _load_client(ctx, prefix, client_cert, client_key)
    return ctx


TrustFailure = Literal["untrusted", "hostname"]
# OpenSSL's X509_V_ERR_HOSTNAME_MISMATCH and X509_V_ERR_IP_ADDRESS_MISMATCH
_MISMATCH_CODES = (62, 64)


def _chain(exc: BaseException) -> list[BaseException]:
    """`exc` and the exceptions it was raised from or while handling, each once."""
    chain: list[BaseException] = []
    current: BaseException | None = exc
    while current is not None and all(current is not seen for seen in chain):
        chain.append(current)
        current = current.__cause__ or current.__context__
    return chain


def trust_failure(exc: BaseException) -> TrustFailure | None:
    """Whether `exc`, or an exception it was raised from, is a failed certificate check:
    `hostname` when the certificate names another host, `untrusted` for any other reason (an
    unknown CA, an expired or self-signed certificate), None when it is no certificate failure."""
    for e in _chain(exc):
        if isinstance(e, ssl.SSLCertVerificationError):
            return "hostname" if e.verify_code in _MISMATCH_CODES else "untrusted"
    return None


def client_cert_refused(exc: BaseException) -> bool:
    """Whether the server ended the handshake with a TLS alert about the client's certificate:
    none sent where one is required (TLS 1.3's certificate_required), or one it does not accept
    (bad_certificate, certificate_unknown, unknown_ca, an expired or revoked one). The alert can
    arrive after the client's side of the handshake is done, at the first read."""
    for e in _chain(exc):
        if isinstance(e, ssl.SSLError) and not isinstance(e, ssl.SSLCertVerificationError):
            reason = str(getattr(e, "reason", None) or "")
            if "ALERT" in reason and ("CERTIFICATE" in reason or "UNKNOWN_CA" in reason):
                return True
    return False


def trust_hint(failure: TrustFailure, where: str, settings: str) -> str:
    """What an error or a log line says about a failed certificate check at `where` (a URL);
    `settings` names what to set for an untrusted certificate, such as `tls.ca_file`."""
    if failure == "hostname":
        return (
            f"the server's certificate does not match the host ({where}): use a host name "
            "the certificate names"
        )
    return f"certificate not trusted: set {settings} ({where})"
