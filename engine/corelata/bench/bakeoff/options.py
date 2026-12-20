"""`corelata bench --scenarios bakeoff`'s own flags (CRL-250): the candidate model, how it is
reached and priced, and what the ledger says of its weights; the config the bench builds from
them and the suite's fixed settings; and the HTTP cap that stops a run."""

import argparse
import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from corelata.bench.bakeoff.ledger import ledger_error
from corelata.bench.schema import RunResult
from corelata.config import ConfigError, CorelataConfig, validate_config

PACK = "icd203-base"
CANDIDATE = "candidate"  # the one backend and model key of a bake-off config
EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")  # the manifest schema's
WEIGHTS_FLAGS = ("licence", "params_total_b", "params_active_b", "serve_memory_gb", "quantisation")
LOCAL = "local"
# a key spent or refused (401), its credit or cap reached (402) or access denied (403)
CAP_STATUSES = (401, 402, 403)
_SHA = re.compile(r"^[0-9a-f]{7,40}$")


class UsageError(ValueError):
    """A bake-off invocation that cannot run; the message says what to change."""


@dataclass(frozen=True)
class Candidate:
    """One model under test, and every invocation argument a ledger row needs."""

    model: str
    base_url: str
    price_in: float  # USD per million input tokens, the list price
    price_out: float
    lab: str
    ledger: Path
    api_key_env: str | None = None
    reasoning_effort: str = "low"
    request_extra: dict[str, Any] = field(default_factory=dict)
    context_window: int = 128000
    open_weight: str | None = None
    self_hostable: str | None = None
    licence: str | None = None
    params_total_b: float | None = None
    params_active_b: float | None = None
    serve_memory_gb: float | None = None
    quantisation: str | None = None
    host: str | None = None
    harness_commit: str | None = None

    def provider_order(self) -> list[str]:
        provider = self.request_extra.get("provider")
        order = provider.get("order") if isinstance(provider, dict) else None
        return [h for h in order if isinstance(h, str)] if isinstance(order, list) else []


def add_arguments(bench: argparse.ArgumentParser) -> None:
    """The bake-off's flags on `corelata bench`; each is refused without `--scenarios
    bakeoff`."""
    group = bench.add_argument_group(
        "model bake-off (--scenarios bakeoff)",
        "run one candidate model in every role and append its drafting and auditing rows to a "
        "ledger (docs/model-bakeoff.md)",
    )
    add = group.add_argument
    add("--model", help="the candidate's model id on the endpoint")
    add("--base-url", help="its OpenAI-compatible endpoint, such as https://openrouter.ai/api/v1")
    add("--api-key-env", help="the environment variable that holds the endpoint's key")
    add("--price-in", type=float, metavar="USD", help="list price per million input tokens")
    add("--price-out", type=float, metavar="USD", help="list price per million output tokens")
    add("--lab", help="the lab that makes the model (the ledger's provider)")
    add("--open-weight", choices=("yes", "no"), help="whether the lab publishes the weights")
    add("--self-hostable", choices=("yes", "partial", "no"), help="the ledger's self_hostable")
    add("--licence", help="the weights' licence, from the model card")
    add("--params-total-b", type=float, metavar="N", help="total parameters, in billions")
    add("--params-active-b", type=float, metavar="N", help="active parameters, in billions")
    add("--serve-memory-gb", type=float, metavar="N", help="serving memory the card states")
    add("--quantisation", help="the precision the card's figures assume, such as fp8")
    add("--host", help="where the model is served, for the notes; 'local' for own hardware")
    add("--reasoning-effort", choices=EFFORTS, help="sent as reasoning.effort (default: suite's)")
    add("--request-extra", metavar="JSON", help="more request body keys, such as provider routing")
    add("--context-window", type=int, metavar="TOKENS", help="the model's window (default 128000)")
    add("--harness-commit", metavar="SHA", help="the corelata commit the run is on, for the ledger")
    add("--ledger", type=Path, help="the ledger CSV to append the two rows to")


_FLAGS = (
    "model",
    "base_url",
    "api_key_env",
    "price_in",
    "price_out",
    "lab",
    "open_weight",
    "self_hostable",
    *WEIGHTS_FLAGS,
    "host",
    "reasoning_effort",
    "request_extra",
    "context_window",
    "harness_commit",
    "ledger",
)
_REQUIRED = ("model", "base_url", "price_in", "price_out", "lab", "ledger", "out")


def _flag(dest: str) -> str:
    return "--" + dest.replace("_", "-")


def read_candidate(
    args: argparse.Namespace, bakeoff: bool, settings: dict[str, Any]
) -> Candidate | None:
    """The candidate a bake-off invocation names; None for any other bench. Raises
    `UsageError` for anything that would make the rows wrong or unrankable."""
    given = [dest for dest in _FLAGS if getattr(args, dest, None) is not None]
    if not bakeoff:
        if given:
            raise UsageError(f"{_flag(given[0])} is for --scenarios bakeoff only")
        return None
    if args.config is not None:
        raise UsageError("--config: a bake-off builds its own config from the suite manifest")
    if args.only:
        raise UsageError("--only: a bake-off row scores the whole suite; leave it out")
    missing = [_flag(d) for d in _REQUIRED if getattr(args, d, None) is None]
    if missing:
        raise UsageError(f"a bake-off needs {', '.join(missing)}")
    blank = [
        d
        for d in _FLAGS
        if isinstance(getattr(args, d, None), str) and not getattr(args, d).strip()
    ]
    if blank:
        raise UsageError(f"{_flag(blank[0])} is empty")
    if not all(math.isfinite(p) and p >= 0 for p in (args.price_in, args.price_out)):
        raise UsageError("--price-in and --price-out are prices: zero or more")
    for name in ("params_total_b", "params_active_b", "serve_memory_gb"):
        value = getattr(args, name, None)
        if value is not None and not (math.isfinite(value) and value > 0):
            raise UsageError(f"{_flag(name)} must be a positive number")
    if args.context_window is not None and args.context_window < 2048:
        raise UsageError("--context-window must be at least 2048")
    if args.harness_commit is not None and not _SHA.match(args.harness_commit):
        raise UsageError("--harness-commit: give the commit's hex sha")
    extra = _request_extra(args.request_extra)
    _check_weights(args, extra, settings)
    error = ledger_error(args.ledger)
    if error is not None:
        raise UsageError(error)
    bench_files = {(args.out / name).resolve() for name in ("bench.json", "bench.json.tmp")}
    if args.ledger.resolve() in bench_files:
        raise UsageError(f"--ledger {args.ledger} is the bench's own report in --out")
    weights = {name: getattr(args, name) for name in WEIGHTS_FLAGS}
    return Candidate(
        model=args.model,
        base_url=args.base_url,
        price_in=args.price_in,
        price_out=args.price_out,
        lab=args.lab,
        ledger=args.ledger,
        api_key_env=args.api_key_env,
        reasoning_effort=args.reasoning_effort or settings["reasoning_effort"],
        request_extra=extra,
        context_window=args.context_window or 128000,
        open_weight=args.open_weight,
        self_hostable=args.self_hostable,
        host=args.host,
        harness_commit=args.harness_commit,
        **weights,
    )


def _request_extra(text: str | None) -> dict[str, Any]:
    if text is None:
        return {}
    try:
        extra = json.loads(text)
    except ValueError as e:
        raise UsageError(f"--request-extra is not JSON: {e}") from None
    if not isinstance(extra, dict):
        raise UsageError("--request-extra must be a JSON object")
    if "reasoning" in extra:
        raise UsageError(
            "--request-extra: set reasoning effort with --reasoning-effort, which sends it as "
            "reasoning.effort and records it in the ledger"
        )
    return extra


def _check_weights(args: argparse.Namespace, extra: dict[str, Any], settings: dict[str, Any]):
    """The ledger's weights claims must be consistent (open weights before self-hosting, the
    card's figures only for open weights), and an open-weight model is reached through a host
    the suite names, pinned, with no fallback."""
    open_weight = args.open_weight == "yes"
    if args.self_hostable in ("yes", "partial") and not open_weight:
        raise UsageError(f"--self-hostable {args.self_hostable} needs --open-weight yes")
    for name in WEIGHTS_FLAGS:
        if getattr(args, name) is not None and not open_weight:
            raise UsageError(f"{_flag(name)} is for an open-weight model (--open-weight yes)")
    if not open_weight or args.host == LOCAL:
        return
    routing = settings["provider_routing"]
    allowed = routing["open_weight_providers"]
    provider = extra.get("provider")
    order = provider.get("order") if isinstance(provider, dict) else None
    pinned = isinstance(order, list) and order and all(isinstance(h, str) for h in order)
    if not pinned or provider.get("allow_fallbacks") is not False:
        raise UsageError(
            "--open-weight yes: pin the host with --request-extra "
            '\'{"provider": {"order": ["<host>"], "allow_fallbacks": false}}\', or give '
            "--host local for a model on your own hardware"
        )
    unknown = [h for h in order if h not in allowed]
    if unknown:
        raise UsageError(
            f"provider.order names {', '.join(unknown)}, which the suite's open_weight_providers "
            f"({', '.join(allowed)}) does not list; adding a host is a new suite version"
        )


def bakeoff_config(candidate: Candidate, settings: dict[str, Any]) -> CorelataConfig:
    """The bench's config: the candidate in every chat role, at the suite's settings, on the
    base pack and the default pipeline. Raises `ConfigError` as `load_config` would."""
    extra = {**candidate.request_extra, "reasoning": {"effort": candidate.reasoning_effort}}
    data = {
        "backends": {
            CANDIDATE: {
                "base_url": candidate.base_url,
                "api_key_env": candidate.api_key_env,
                "timeout_s": 600,  # a reasoning model may think a long while; shapes no output
            }
        },
        "models": {
            CANDIDATE: {
                "backend": CANDIDATE,
                "name": candidate.model,
                "context_window": candidate.context_window,
                "max_output_tokens": settings["max_output_tokens"],
                "temperature": settings["temperature"],
                "request_extra": extra,
            }
        },
        "roles": {role: {"model": CANDIDATE} for role in ("gate", "writer", "conveyor", "auditor")},
        "standards": {"default_pack": PACK},
    }
    try:
        cfg = CorelataConfig.model_validate(data)
    except ValidationError as e:
        first = e.errors()[0]
        where = ".".join(str(p) for p in first["loc"])
        raise ConfigError(f"bake-off config: {where}: {first['msg']}") from e
    errors = [i.message for i in validate_config(cfg) if i.level == "error"]
    if errors:
        raise ConfigError(f"bake-off config: {errors[0]}")
    return cfg


def http_stop(result: RunResult) -> str | None:
    """`run_bench`'s stop: the first status that says the key cannot go on (CRL-250)."""
    capped = [s for s in result.http_status_failures if s in CAP_STATUSES]
    return f"HTTP {capped[0]}" if capped else None
