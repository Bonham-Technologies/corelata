"""Construct backends from config; third parties add kinds via the corelata.backends group."""

import os
from collections.abc import Callable
from importlib.metadata import entry_points
from pathlib import Path

from corelata.config import BackendConfig, ConfigError, CorelataConfig
from corelata.llm.openai_compat import OpenAICompatBackend
from corelata.llm.types import Backend
from corelata.tls import TlsFileError, ssl_context

BackendFactory = Callable[[str, BackendConfig], Backend]


def _openai_compat_for(site_ca: Path | None) -> BackendFactory:
    """The openai_compat factory, trusting the site's CA (tls.ca_file, CRL-276) beside the
    backend's own; a closure, so a plugin kind's factory keeps its (name, config) signature."""

    def factory(name: str, cfg: BackendConfig) -> Backend:
        api_key = os.environ.get(cfg.api_key_env) if cfg.api_key_env else None
        try:
            verify = ssl_context(
                site_ca, cfg.ca_file, cfg.client_cert, cfg.client_key, backend=name
            )
        except TlsFileError as e:
            raise ConfigError(str(e)) from None
        return OpenAICompatBackend(
            name,
            cfg.base_url,
            api_key=api_key,
            max_concurrency=cfg.max_concurrency,
            timeout_s=cfg.timeout_s,
            stream=cfg.stream,
            total_timeout_s=cfg.total_timeout_s,
            verify=verify,
        )

    return factory


def available_kinds(site_ca: Path | None = None) -> dict[str, BackendFactory]:
    """Every backend kind; a plugin kind (corelata.backends) gets the backend's config only, so
    tls.ca_file reaches openai_compat backends alone."""
    kinds: dict[str, BackendFactory] = {"openai_compat": _openai_compat_for(site_ca)}
    for ep in entry_points(group="corelata.backends"):
        kinds.setdefault(ep.name, ep.load())
    return kinds


def build_backends(cfg: CorelataConfig) -> dict[str, Backend]:
    kinds = available_kinds(cfg.tls.ca_file)
    backends: dict[str, Backend] = {}
    for name, bcfg in cfg.backends.items():
        factory = kinds.get(bcfg.kind)
        if factory is None:
            raise ConfigError(
                f"backend '{name}': unknown kind '{bcfg.kind}' "
                f"(available: {', '.join(sorted(kinds))})"
            )
        backends[name] = factory(name, bcfg)
    return backends
