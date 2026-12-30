"""`corelata doctor` (spec §10.2): check an installation end to end and say how to fix what is
wrong. Every check reports pass, warn or fail with a plain-language fix. Adapted from Coglossa:
no scorer or language tiers; a standards-pack check instead."""

import asyncio
import contextlib
import os
import re
import secrets
import ssl
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, ValidationError

from corelata.bench.bakeoff import load_manifests
from corelata.config import (
    ConfigError,
    CorelataConfig,
    EvidenceQuotes,
    ModelConfig,
    ModelKind,
    StructuredOutput,
    audit_file,
    load_config,
)
from corelata.ingest import ocr
from corelata.integrations.coglossa import CoglossaClient
from corelata.llm.agent import (
    build_request,
    extract_json,
    rejection_errors,
    repair_messages,
    reply_reasoning,
    request_messages,
)
from corelata.llm.payload import render_input
from corelata.llm.registry import build_backends
from corelata.llm.types import (
    Backend,
    BackendError,
    ChatMessage,
    ChatRequest,
    ChatResponse,
    ContextOverflowError,
    OutputTruncatedError,
    TransientBackendError,
)
from corelata.pipeline import load_run_pack
from corelata.prompts.check import validate_prompts
from corelata.prompts.library import PromptLibrary
from corelata.qualification import JOB_OF, QualificationRecord, describe, listed_id
from corelata.schema import (
    CheckStatus,
    ClaimSupport,
    DoctorCheck,
    DoctorReport,
    GateVerdict,
    Quote,
    ReportBody,
)
from corelata.stages.audit import auditor_payload
from corelata.stages.audit_schema import audit_output_type, to_audit_output
from corelata.stages.challenge import challenger_payload, counter_case_type
from corelata.stages.context import estimate_tokens
from corelata.stages.rank import score_batch
from corelata.stages.verify import verifier_payload
from corelata.standards.loader import PACK_NAME_MAX_LENGTH, PACK_NAME_PATTERN, PackError, list_packs
from corelata.storage import (
    ProbeLeftover,
    StorageError,
    build_storage,
    describe_storage,
    storage_call,
)
from corelata.store import qualifications
from corelata.store.db import Database, database_url, redact
from corelata.store.migrate import connect_error, migration_state
from corelata.tls import TrustFailure, ssl_context, trust_failure, trust_hint
from corelata.worker.execute import DB_ERRORS

PING_SCHEMA = {
    "type": "object",
    "properties": {"ok": {"type": "boolean"}},
    "required": ["ok"],
    "additionalProperties": False,
}
# The structured-output probe (R-M12-3) asks for the gate's real output type through the request
# builder every stage uses, so the server sees the same strict schema a run sends. The input is
# gate-shaped, so the synthetic responder (the fake server, the demo stack) answers it.
PROBE_SYSTEM = (
    "You judge whether a source passage supports an analyst's statement.\n"
    "Return your verdict on INPUT_JSON.value_statement against INPUT_JSON.units as one JSON object."
)
PROBE_PAYLOAD: dict[str, Any] = {
    "task": "gate",
    "value_statement": "The port of Tarvos expanded its container capacity in 2026.",
    "digests": [],
    "units": [
        {
            "ref": "probe/u1",
            "text": "Tarvos opened a second container terminal in May 2026, adding 70 percent "
            "to its container capacity.",
            "locator": "para 1",
            "source": "probe.txt",
        }
    ],
}
# The auditor probe (R-M13-1) sends the auditor's real by-rule schema for the configured pack:
# one required property per rule (17 for icd203-base), with these two units and two claims as
# its `UnitRef` and `ClaimId` enums. The input is auditor-shaped (`stages.audit.auditor_payload`),
# so the synthetic responder answers it.
AUDIT_PROBE_SYSTEM = (
    "You audit a draft intelligence report against every rule in INPUT_JSON.rules.\n"
    "Return one finding per rule, keyed by rule id, and a short summary, as one JSON object."
)
AUDIT_PROBE_UNITS: list[dict[str, str]] = [
    {"ref": "probe/u1", "text": PROBE_PAYLOAD["units"][0]["text"]},
    {
        "ref": "probe/u2",
        "text": "The terminal was financed by a loan from the Kelmar state development bank.",
    },
]
AUDIT_PROBE_CLAIMS = ["c1", "c2"]
AUDIT_PROBE_DRAFT = ReportBody.model_validate(
    {
        "title": "Tarvos container capacity",
        "handling_marking": "UNCLASSIFIED",
        "key_judgments": [
            {
                "text": "Tarvos expanded its container capacity in 2026.",
                "confidence": "high",
                "claim_ids": ["c1", "c2"],
            }
        ],
        "scope_note": "One port notice; nothing set aside.",
        "sources": [{"source_id": "probe", "descriptor": "official government publication"}],
        "analysis": [
            {
                "heading": "Capacity",
                "paragraphs": [
                    {
                        "text": "A second terminal opened in May 2026 with state bank funding.",
                        "claim_ids": ["c1", "c2"],
                    }
                ],
            }
        ],
        "alternatives": [],
        "gaps_and_indicators": ["Throughput figures for the new terminal."],
        "claims": [
            {
                "id": "c1",
                "text": "Tarvos opened a second container terminal in May 2026.",
                "kind": "fact",
                "evidence": ["probe/u1"],
            },
            {
                "id": "c2",
                "text": "A state development bank financed the terminal.",
                "kind": "fact",
                "evidence": ["probe/u2"],
            },
        ],
    }
)
# CRL-93: with `pipeline.evidence_quotes` on, a run's draft quotes its units and the auditor
# reads each quote next to its unit (`stages.audit.cited_unit_payload`); the probe does too.
AUDIT_PROBE_QUOTES: dict[str, dict[str, str]] = {
    "c1": {"ref": "probe/u1", "text": "Tarvos opened a second container terminal in May 2026"},
    "c2": {"ref": "probe/u2", "text": "financed by a loan from the Kelmar state development bank"},
}


def audit_probe_input(quoting: bool) -> tuple[ReportBody, list[dict[str, Any]]]:
    """The auditor probe's draft and cited units; with `quoting` each claim quotes its unit."""
    if not quoting:
        return AUDIT_PROBE_DRAFT, AUDIT_PROBE_UNITS
    claims = [
        c.model_copy(update={"quotes": [Quote(**AUDIT_PROBE_QUOTES[c.id])]})
        for c in AUDIT_PROBE_DRAFT.claims
    ]
    units = [
        {
            **u,
            "quotes": [
                {"claim_id": cid, "text": q["text"]}
                for cid, q in AUDIT_PROBE_QUOTES.items()
                if q["ref"] == u["ref"]
            ],
        }
        for u in AUDIT_PROBE_UNITS
    ]
    return AUDIT_PROBE_DRAFT.model_copy(update={"claims": claims}), units


# CRL-145: the verifier probe sends the verifier's real schema (`ClaimSupport`, an enum verdict and
# a reason) with the auditor probe's first claim and the unit it cites, in the shape a run sends
# (`stages.verify.verifier_payload`), so the synthetic responder answers it.
VERIFY_PROBE_SYSTEM = (
    "You check whether the passages in INPUT_JSON.cited_units support INPUT_JSON.claim.\n"
    "Return your verdict and a one-sentence reason as one JSON object."
)


def verify_probe_payload(quoting: bool) -> dict[str, Any]:
    """The verifier probe's input; with `quoting` the unit lists the claim's quote, as in a run
    with `pipeline.evidence_quotes` on."""
    draft, units = audit_probe_input(quoting)
    claim = draft.claims[0]
    cited = [
        {"ref": u["ref"], "text": u["text"]}
        | ({"quotes": [q.text for q in claim.quotes if q.ref == u["ref"]]} if quoting else {})
        for u in units
        if u["ref"] in claim.evidence
    ]
    return verifier_payload(claim, cited)


# CRL-280: the challenger probe sends the challenger's real schema (`CounterCase`) with the auditor
# probe's key judgment, its claims and the units they cite, in the shape a run sends.
CHALLENGE_PROBE_SYSTEM = (
    "You argue against INPUT_JSON.judgment from the passages in INPUT_JSON.units alone.\n"
    "Return the counter-case and the words of the passages it quotes as one JSON object."
)


# CRL-171: the ranker probe, one small embeddings or rerank call as a run sends it
# (`stages.rank.score_batch`): the probe statement against its unit and an unrelated one.
RANKER_PROBE_DOCUMENTS = [
    PROBE_PAYLOAD["units"][0]["text"],
    "The city council approved a new cycle lane along the harbour front.",
]

# CRL-211: the context-window probe. A server whose real window is smaller than a model's
# `context_window` and that cuts the prompt instead of refusing it (Ollama past its window) leaves
# the gate, writer and auditor reading part of the sources with nothing said. A model whose
# server reports no window gets one prompt near its configured window, three fresh markers at
# its start, middle and end, and is asked for all three back.
WINDOW_SYSTEM = (
    "You copy three codes from a long input and ignore everything else in it.\n"
    "Return INPUT_JSON.start, INPUT_JSON.middle and INPUT_JSON.end exactly as given, as one JSON "
    "object."
)
WINDOW_MARKERS = ("start", "middle", "end")
# words one token each in the common BPE tokenizers, so a prompt of N words is about N tokens
WINDOW_FILLER = (
    *("the", "of", "and", "to", "in", "is", "that", "it", "was", "for"),
    *("on", "are", "with", "as", "be", "at", "by", "this", "from", "or"),
)
WINDOW_FILL = 0.88  # the share of the window, less the reply's room, the prompt fills
WINDOW_REPLY_ROOM = 1024  # the most tokens the probe gives the reply (its own max_tokens)
# CRL-240: the most it gives a model doctor saw reason, which can spend WINDOW_REPLY_ROOM thinking
# before it copies the markers; at most a quarter of the window, so the prompt still fills most
# of it, and never less than WINDOW_REPLY_ROOM
WINDOW_REASONING_ROOM = 4096
WINDOW_READ = 0.95  # a prompt token count of at least this share of the words sent: read whole


class WindowEcho(BaseModel):
    """The window probe's reply: the three markers, copied. Not a run's type, so not in
    `schema/` (CRL-211)."""

    start: str
    middle: str
    end: str


def window_markers() -> dict[str, str]:
    """Fresh markers each run, so no server answers the probe from a cache (CRL-211)."""
    return {name: f"{name.upper()}-{secrets.token_hex(4).upper()}" for name in WINDOW_MARKERS}


def window_payload(markers: dict[str, str], words: int) -> dict[str, Any]:
    """The probe's input: the markers around two halves of `words` filler words. `render_input`
    keeps the key order, so the start marker opens the prompt and the end marker closes it."""
    half = words // 2
    return {
        "task": "window",
        "start": markers["start"],
        "filler_a": _filler(half),
        "middle": markers["middle"],
        "filler_b": _filler(words - half),
        "end": markers["end"],
    }


def _filler(words: int) -> str:
    return " ".join(WINDOW_FILLER[i % len(WINDOW_FILLER)] for i in range(words))


PING_OK = "test completion succeeded"
ERROR_CHARS = 200  # a server's error text in a check message is cut to this
SIMILAR_MAX = 5  # served ids a missing model's fix suggests

_ORDER = {CheckStatus.PASS: 0, CheckStatus.WARN: 1, CheckStatus.FAIL: 2}

BackendsFactory = Callable[[CorelataConfig], dict[str, Backend]]


def _check(name: str, status: CheckStatus, message: str, fix: str = "") -> DoctorCheck:
    return DoctorCheck(name=name, status=status, message=message, fix=fix)


def _crashed(name: str, e: Exception) -> DoctorCheck:
    return _check(name, CheckStatus.FAIL, f"internal error: {type(e).__name__}: {e}")


def _cut(text: str, limit: int = ERROR_CHARS) -> str:
    """One line of at most `limit` characters: a server's error body can be long."""
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _prefix(model_id: str) -> str:
    """The part before the first `/` or `:` (`openai` of `openai/gpt-4.1`, `phi4-mini` of
    `phi4-mini:3.8b`)."""
    return re.split(r"[/:]", model_id, maxsplit=1)[0]


def _served(name: str, served: list[str]) -> bool:
    return listed_id(name, served) is not None


def _similar(model_id: str, served: list[str]) -> list[str]:
    """Up to SIMILAR_MAX served ids with the same prefix as `model_id`, ignoring case (R-M17-4),
    sorted (R-M12-2)."""
    prefix = _prefix(model_id).casefold()
    return sorted({s for s in served if _prefix(s).casefold() == prefix})[:SIMILAR_MAX]


def _guard(name: str, fn: Callable[[], DoctorCheck]) -> DoctorCheck:
    """A diagnostic reports every check: an unexpected error becomes that check's failure."""
    try:
        return fn()
    except Exception as e:  # noqa: BLE001
        return _crashed(name, e)


async def _aguard(name: str, fn: Callable[[], Awaitable[DoctorCheck]]) -> DoctorCheck:
    try:
        return await fn()
    except Exception as e:  # noqa: BLE001
        return _crashed(name, e)


async def run_doctor(
    config_path: Path,
    *,
    probe: bool = True,
    backends_factory: BackendsFactory = build_backends,
    coglossa_transport: httpx.AsyncBaseTransport | None = None,
) -> DoctorReport:
    try:
        # off the event loop, like every filesystem walk below: the API runs doctor (CRL-113)
        cfg, issues = await asyncio.to_thread(load_config, config_path)
    except ConfigError as e:
        return DoctorReport.of(
            [_check("config", CheckStatus.FAIL, str(e), "edit the file; see corelata.example.yaml")]
        )
    checks = [_check("config", CheckStatus.PASS, f"{config_path} is valid")]
    checks += [_check("config", CheckStatus.WARN, i.message) for i in issues]
    checks.append(await asyncio.to_thread(_guard, "prompts", lambda: _prompts(cfg)))
    checks.append(await asyncio.to_thread(_guard, "pack", lambda: _pack(cfg)))
    checks.append(await asyncio.to_thread(_guard, "pack names", lambda: _pack_names(cfg)))
    checks.append(_guard("roles", lambda: _auditor_independence(cfg)))
    if cfg.roles.challenger is not None:
        challenger = cfg.roles.challenger.model
        checks.append(_guard("challenger role", lambda: _challenger_independence(cfg, challenger)))
    served: dict[str, list[str]] = {}
    checks += await _backends(cfg, probe, backends_factory, served)
    database = await _aguard("database", lambda: _database(cfg))
    checks.append(database)
    checks += await _qualifications(cfg, served, database.status is CheckStatus.PASS)
    # off the event loop: the API runs doctor for Settings, and S3 is a network call
    checks.append(await storage_call(_guard, "storage", lambda: _storage(cfg)))
    # off the event loop: it looks at the audit file's path, which may be on a slow disk
    checks.append(await asyncio.to_thread(_guard, "audit", lambda: _audit_sink(cfg)))
    checks.append(await _aguard("coglossa", lambda: _coglossa(cfg, probe, coglossa_transport)))
    # off the event loop: it starts tesseract, and the API runs doctor for Settings
    checks.append(await asyncio.to_thread(_guard, "ocr", lambda: _ocr(cfg)))
    checks.append(await asyncio.to_thread(_guard, "fips", _fips))
    checks += _hosted(cfg)
    return DoctorReport.of(checks)


def _hosted(cfg: CorelataConfig) -> list[DoctorCheck]:
    """The hosted demo's settings (M19), each a line only when it is set. validate_config has
    already failed the config check for a variable that is not set; the kick URL is never called
    here, since a call would start a worker."""
    checks = []
    if cfg.worker.kick_url:
        checks.append(
            _check("worker", CheckStatus.PASS, f"kicks {cfg.worker.kick_url} when a job is queued")
        )
    if cfg.auth.proxy_secret_env:
        checks.append(
            _check(
                "auth",
                CheckStatus.PASS,
                f"requests without the X-Corelata-Proxy-Secret header ({cfg.auth.proxy_secret_env})"
                " are refused, /api/health excepted",
            )
        )
    return checks


async def _coglossa(
    cfg: CorelataConfig, probe: bool, transport: httpx.AsyncBaseTransport | None
) -> DoctorCheck:
    integration = cfg.integrations.coglossa
    if integration is None:
        return _check("coglossa", CheckStatus.PASS, "integrations.coglossa not configured")
    if not probe:
        return _check("coglossa", CheckStatus.PASS, f"configured: {integration.base_url}")
    var = integration.api_key_env
    if var and os.environ.get(var) == "":
        return _check(
            "coglossa",
            CheckStatus.FAIL,
            f"{var} is empty",
            f"set {var} to Coglossa's API key in the API and worker environment",
        )
    url = integration.base_url.rstrip("/") + "/api/health"
    try:
        headers = CoglossaClient(integration)._headers(None)
        # CRL-276: what the fetch trusts, the public CAs and tls.ca_file
        verify = await asyncio.to_thread(ssl_context, cfg.tls.ca_file)
        async with httpx.AsyncClient(transport=transport, timeout=10.0, verify=verify) as c:
            response = await c.get(url, headers=headers)
    except (httpx.HTTPError, httpx.InvalidURL, ssl.SSLError) as e:  # SSLError: a TLS alert
        if (failure := trust_failure(e)) is not None:
            return _check(
                "coglossa",
                CheckStatus.FAIL,
                trust_hint(failure, integration.base_url, "tls.ca_file"),
                _trust_fix(failure, "tls.ca_file", "integrations.coglossa.base_url"),
            )
        return _check(
            "coglossa",
            CheckStatus.FAIL,
            f"cannot reach Coglossa at {integration.base_url}: {str(e) or type(e).__name__}",
            "check integrations.coglossa.base_url and that Coglossa is up",
        )
    if response.status_code in (401, 403):
        return _check(
            "coglossa",
            CheckStatus.FAIL,
            f"{url} answered {response.status_code}: Coglossa rejected the key "
            f"({var or 'no api_key_env is set'})",
            "check the API key and integrations.coglossa.api_key_env",
        )
    if response.status_code != 200:
        return _check(
            "coglossa",
            CheckStatus.FAIL,
            f"{url} answered {response.status_code}",
            "check integrations.coglossa.base_url: it should be Coglossa's root URL",
        )
    return _check("coglossa", CheckStatus.PASS, f"Coglossa at {integration.base_url} answers")


def _ocr(cfg: CorelataConfig) -> DoctorCheck:
    """ingest.ocr (CRL-95): whether Tesseract is installed, which languages it has, and a warning
    when OCR is on without it or without a configured language."""
    mode = cfg.ingest.ocr
    wanted = cfg.ingest.ocr_languages
    install = (
        "install tesseract-ocr and a tesseract-ocr-<language> pack for each of "
        f"{', '.join(wanted)} (the app image has them; operator guide, Scanned PDFs)"
    )
    if ocr.tesseract_path() is None:
        if mode == "off":
            return _check("ocr", CheckStatus.PASS, "ingest.ocr is off; tesseract is not installed")
        return _check(
            "ocr",
            CheckStatus.WARN,
            "ingest.ocr is auto but tesseract is not installed: uploads with scanned PDF pages "
            "will be refused",
            f"{install}, or set ingest.ocr: off",
        )
    try:
        version = ocr.tesseract_version()
        languages = [lang for lang in ocr.installed_languages() if lang != "osd"]
    except ocr.OcrError as e:
        return _check(
            "ocr", CheckStatus.WARN, f"tesseract is installed but does not run: {e}", install
        )
    found = f"tesseract {version} with languages {', '.join(languages) or 'none'}"
    missing = [lang for lang in wanted if lang not in languages]
    if mode == "auto" and missing:
        return _check(
            "ocr",
            CheckStatus.WARN,
            f"ingest.ocr is auto but {found} lacks {', '.join(missing)}: uploads with scanned "
            "PDF pages will be refused",
            f"add the tesseract-ocr-<language> pack for {', '.join(missing)} to the image "
            "(operator guide, Scanned PDFs), or remove it from ingest.ocr_languages",
        )
    if mode == "off":
        return _check("ocr", CheckStatus.PASS, f"ingest.ocr is off; {found}")
    return _check("ocr", CheckStatus.PASS, f"ingest.ocr is auto ({', '.join(wanted)}); {found}")


def _same_model(cfg: CorelataConfig, one: str, other: str) -> str | None:
    """How two config keys are the same served model, or None when they are not: the same key, or
    two keys that name one model on one backend."""

    def served(key: str) -> tuple[str, str]:
        model = cfg.models[key]
        return model.backend, model.name or key

    if one == other:
        return one
    if served(one) == served(other):
        backend, model_id = served(one)
        return f"{one} and {other} both serve {model_id} on {backend}"
    return None


def _auditor_independence(cfg: CorelataConfig) -> DoctorCheck:
    """CRL-141: warn, never fail, when the auditor is the writer's model. A model judging its own
    drafts tends to favour them; the same served model under two config keys counts as the same."""
    writer, auditor = cfg.roles.writer.model, cfg.roles.auditor.model
    same = _same_model(cfg, writer, auditor)
    if same is None:
        return _check(
            "roles",
            CheckStatus.PASS,
            f"the auditor ({auditor}) is a different model from the writer ({writer})",
        )
    return _check(
        "roles",
        CheckStatus.WARN,
        f"the writer and the auditor are the same model ({same}): a model tends to favour its "
        "own drafts when it audits them",
        "if you have a second model, preferably from a different model family, set "
        "roles.auditor.model to it; runs work as they are",
    )


def _challenger_independence(cfg: CorelataConfig, challenger: str) -> DoctorCheck:
    """CRL-280: likewise when the challenger is the writer's model."""
    writer = cfg.roles.writer.model
    same = _same_model(cfg, writer, challenger)
    if same is None:
        return _check(
            "challenger role",
            CheckStatus.PASS,
            f"the challenger ({challenger}) is a different model from the writer ({writer})",
        )
    return _check(
        "challenger role",
        CheckStatus.WARN,
        f"the writer and the challenger are the same model ({same}): a model tends to favour its "
        "own drafts when it argues against them",
        "if you have a second model, preferably from a different model family, set "
        "roles.challenger.model to it; runs work as they are",
    )


def _prompts(cfg: CorelataConfig) -> DoctorCheck:
    try:
        validate_prompts(cfg, PromptLibrary(cfg.prompts_dir))
    except ConfigError as e:
        return _check(
            "prompts", CheckStatus.FAIL, str(e), "fix or remove the override in prompts_dir"
        )
    return _check("prompts", CheckStatus.PASS, "every prompt renders")


def _pack(cfg: CorelataConfig) -> DoctorCheck:
    try:
        pack = load_run_pack(cfg, None)
    except PackError as e:
        return _check(
            "pack",
            CheckStatus.FAIL,
            str(e),
            "fix standards.default_pack / default_profile or the pack directory",
        )
    profile = f" with profile {pack.profile}" if pack.profile else ""
    return _check(
        "pack", CheckStatus.PASS, f"{pack.name} {pack.version}{profile}: {len(pack.rules)} rules"
    )


def _addressable(name: str) -> bool:
    return len(name) <= PACK_NAME_MAX_LENGTH and PACK_NAME_PATTERN.match(name) is not None


def _pack_names(cfg: CorelataConfig) -> DoctorCheck:
    """A pack directory the API cannot address loads fine but has no `/api/packs/{name}` routes,
    so the Audit tab shows rule ids instead of titles for runs on it (CRL-16, R-M9-7). The rules
    are the route's own: the pattern and the length limit (R-M10-4)."""
    names = [p.name for p in list_packs(cfg.standards.packs_dir)]
    bad = sorted(name for name in names if not _addressable(name))
    if not bad:
        return _check("pack names", CheckStatus.PASS, "every pack directory is addressable")
    noun = "directory" if len(bad) == 1 else "directories"
    return _check(
        "pack names",
        CheckStatus.WARN,
        f"{len(bad)} pack {noun} cannot be addressed through the API: {', '.join(bad)}",
        f"rename to lowercase letters, digits and hyphens ({PACK_NAME_PATTERN.pattern}), at most "
        f"{PACK_NAME_MAX_LENGTH} characters, and point standards.default_pack at the new name",
    )


async def _backends(
    cfg: CorelataConfig, probe: bool, factory: BackendsFactory, served: dict[str, list[str]]
) -> list[DoctorCheck]:
    """The backends' and the models' checks; fills `served` with the ids each backend that
    answered lists."""
    try:
        backends = factory(cfg)
    except ConfigError as e:
        return [_check("backends", CheckStatus.FAIL, str(e), "fix the backend kind")]
    except Exception as e:  # noqa: BLE001
        return [_crashed("backends", e)]
    checks: list[DoctorCheck] = []
    try:
        for name, backend in backends.items():
            try:
                checks += await _backend(cfg, name, backend, probe, served)
            except Exception as e:  # noqa: BLE001
                checks.append(_crashed(f"backend {name}", e))
    finally:
        for backend in backends.values():
            with contextlib.suppress(Exception):
                await backend.aclose()
    return checks


async def _backend(
    cfg: CorelataConfig,
    name: str,
    backend: Backend,
    probe: bool,
    served_by: dict[str, list[str]],
) -> list[DoctorCheck]:
    label = f"backend {name}"
    try:
        served = served_by[name] = await backend.list_models()
    except BackendError as e:
        if (failure := trust_failure(e)) is not None:  # CRL-276: not a bare connection error
            # the server's address only: a user and password in base_url stay out of the report
            bare = httpx.URL(cfg.backends[name].base_url).copy_with(username=None, password=None)
            url = str(bare).rstrip("/")
            settings = f"tls.ca_file or backends.{name}.ca_file"
            return [
                _check(
                    label,
                    CheckStatus.FAIL,
                    trust_hint(failure, url, settings),
                    _trust_fix(failure, settings, f"backends.{name}.base_url"),
                )
            ]
        return [
            _check(
                label,
                CheckStatus.FAIL,
                f"unreachable: {_cut(str(e))}",
                "check the URL and that the server is up; for an https:// server signed by the "
                f"site's own CA, set tls.ca_file or backends.{name}.ca_file",
            )
        ]
    # R-M12-2: a count and the configured models' state, never the served list (468 ids on
    # OpenRouter)
    state = [
        f"{key} → {m.name or key} {'found' if _served(m.name or key, served) else 'missing'}"
        for key, m in cfg.models.items()
        if m.backend == name
    ]
    noun = "model" if len(served) == 1 else "models"
    summary = "; ".join([f"serves {len(served)} {noun}", *state])
    checks = [_check(label, CheckStatus.PASS, summary)]
    # CRL-211: one window probe per served id, window and reply room, whichever keys share them
    windows: dict[tuple[str, int, int], _WindowProbe] = {}
    for key, model in cfg.models.items():
        if model.backend != name:
            continue
        try:
            check, pinged, reasons = await _model(key, model, backend, served, probe)
        except Exception as e:  # noqa: BLE001
            check, pinged, reasons = _crashed(f"model {key}", e), False, False
        checks.append(check)
        # R-M13-1: the auditor's schema is the largest a run sends; probe it on its own line
        # once the model has answered the test completion
        if key == cfg.roles.auditor.model and pinged:
            audit = f"model {key} auditor schema"
            checks.append(
                await _aguard(
                    audit, lambda a=audit, k=key, m=model: _auditor_schema(cfg, a, k, m, backend)
                )
            )
        # CRL-145: the verifier's schema, when the role is set, on its own line likewise
        verifier = cfg.roles.verifier
        if verifier is not None and key == verifier.model and pinged:
            verify = f"model {key} verifier schema"
            checks.append(
                await _aguard(
                    verify, lambda v=verify, k=key, m=model: _verifier_schema(cfg, v, k, m, backend)
                )
            )
        # CRL-280: the challenger's schema, when the role is set, on its own line likewise
        challenger = cfg.roles.challenger
        if challenger is not None and key == challenger.model and pinged:
            challenge = f"model {key} challenger schema"
            checks.append(
                await _aguard(
                    challenge,
                    lambda c=challenge, k=key, m=model: _challenger_schema(c, k, m, backend),
                )
            )
        # CRL-211: the model's context window, last of its lines
        if model.kind is ModelKind.CHAT and _served(model.name or key, served):
            window = f"model {key} context window"
            try:
                line = await _window(
                    window, key, model, backend, probe and pinged, reasons, windows
                )
            except Exception as e:  # noqa: BLE001
                line = _crashed(window, e)
            if line is not None:
                checks.append(line)
    return checks


def _trust_fix(failure: TrustFailure, settings: str, url_setting: str) -> str:
    """The fix for a failed certificate check (CRL-276)."""
    if failure == "hostname":
        return f"set {url_setting} to a host name the server's certificate names"
    return (
        f"put the PEM file of the CA that signed the server's certificate in the config "
        f"directory and set {settings} to it (docs/operator-guide.md, TLS)"
    )


def _ping(model_id: str, mode: StructuredOutput, extra: dict[str, Any]) -> ChatRequest:
    """`extra`: the model's request_extra, which every request to it carries (CRL-140)."""
    return ChatRequest(
        model=model_id,
        messages=[
            ChatMessage(role="system", content='Reply with the JSON object {"ok": true}.'),
            ChatMessage(role="user", content=render_input({"task": "ping"})),
        ],
        schema_name="Ping",
        json_schema=PING_SCHEMA,
        structured_output=mode,
        temperature=0,
        max_tokens=50,
        extra=dict(extra),
    )


async def _model(
    key: str, model: ModelConfig, backend: Backend, served: list[str], probe: bool
) -> tuple[DoctorCheck, bool, bool]:
    """The `model <key>` check, whether the model answered the test completion, which is what
    decides if the model can take a further probe (the auditor's schema line), and whether it
    reasons, which gives its window probe more room (CRL-240): its test completion or its reply
    in the configured mode carried reasoning (a server may drop it under structured output while
    the model still spends tokens on it), or its test completion was cut at 50 tokens, as a
    reasoning model's often is."""
    label = f"model {key}"
    model_id = model.name or key
    if not _served(model_id, served):
        similar = _similar(model_id, served)
        fix = (
            f"set models.{key}.name to a served id, such as: {', '.join(similar)}"
            if similar
            else f"set models.{key}.name to a served id; see the server's model list"
        )
        return (
            _check(
                label,
                CheckStatus.FAIL,
                f"'{model_id}' is not served by backend {model.backend}",
                fix,
            ),
            False,
            False,
        )
    if not probe:
        return _check(label, CheckStatus.PASS, "served"), False, False
    if model.kind is not ModelKind.CHAT:
        return await _ranker(label, key, model, backend), False, False
    parts: list[DoctorCheck] = []
    reply: ChatResponse | None = None  # the reply in the configured mode, for the reasoning part
    pinged_reply: ChatResponse | None = None  # the test completion's, for the window probe
    cut = False
    try:
        reply = await backend.chat(_ping(model_id, StructuredOutput.NONE, model.request_extra))
        pinged_reply = reply
        parts.append(_check(label, CheckStatus.PASS, PING_OK))
    except OutputTruncatedError:  # cut at max_tokens: the model answered
        cut = True
        parts.append(_check(label, CheckStatus.PASS, PING_OK))
    except BackendError as e:
        parts.append(
            _check(
                label,
                CheckStatus.FAIL,
                f"test completion failed: {_cut(str(e))}",
                "check the model id and server logs",
            )
        )
    pinged = parts[0].status is CheckStatus.PASS
    if model.structured_output is not StructuredOutput.NONE and pinged:
        probed, reply = await _structured(label, key, model, backend)
        parts.append(probed)
    if reply is not None and all(c.status is not CheckStatus.FAIL for c in parts):
        # CRL-140: a server may drop the reasoning under structured output (version, flags);
        # a failed line ends with its failure, which matters more
        reasoned = "present" if reply_reasoning(reply) else "absent"
        parts.append(
            _check(
                label, CheckStatus.PASS, f"reasoning: {reasoned} under {model.structured_output}"
            )
        )
    worst = max(parts, key=lambda c: _ORDER[c.status])
    fix = next((c.fix for c in parts if c.status is not CheckStatus.PASS), "")
    reasons = cut or any(r is not None and reply_reasoning(r) for r in (pinged_reply, reply))
    return _check(label, worst.status, "; ".join(c.message for c in parts), fix), pinged, reasons


async def _ranker(label: str, key: str, model: ModelConfig, backend: Backend) -> DoctorCheck:
    """CRL-171: an embeddings or rerank model (the ranker role's) gets one small scoring call
    instead of the test completion, sent as a run sends it. It fails when the call does: a run
    would fall back to lexical weighting on every report and name that among its degradations."""
    try:
        scores = await score_batch(
            backend, key, model, PROBE_PAYLOAD["value_statement"], RANKER_PROBE_DOCUMENTS
        )
    except BackendError as e:
        path = "embeddings" if model.kind is ModelKind.EMBEDDINGS else "rerank"
        return _check(
            label,
            CheckStatus.FAIL,
            f"{model.kind} call failed: {_cut(str(e))}; runs fall back to lexical weighting",
            f"check that the server serves POST {path} under backends.{model.backend}.base_url "
            f"for this model, or set models.{key}.kind to what it serves",
        )
    shown = ", ".join(f"{s:.3f}" for s in scores)
    return _check(label, CheckStatus.PASS, f"{model.kind} call succeeded (scores {shown})")


def _fixes(key: str, mode: StructuredOutput) -> tuple[str, str]:
    """The fix for a rejected request and for a reply that is not the requested JSON (R-M12-9,
    R-M13-8). A `none` model sends no response format, so its server cannot reject a schema."""
    schema_fix = f"set models.{key}.structured_output to json_object or none"
    if mode is StructuredOutput.JSON_OBJECT:
        return "check the model id and server logs", (
            f"set models.{key}.structured_output to none, or pick a model that follows a "
            "JSON schema"
        )
    if mode is StructuredOutput.NONE:
        return "check the model id and server logs", (
            "pick a model that follows a JSON schema given in the prompt"
        )
    return schema_fix, schema_fix


async def _probe(
    label: str,
    key: str,
    model: ModelConfig,
    backend: Backend,
    output_type: type[BaseModel],
    system: str,
    payload: dict[str, Any],
    parse: Callable[[str], object],
    *,
    works: str,
    needs: str,
) -> tuple[DoctorCheck, ChatResponse | None]:
    """One structured call exactly as a run makes it: the stages' request builder, so the backend
    applies `strict_json_schema` as in a run, no `max_tokens` of its own (the model's cap if it
    has one, else none), and the one repair turn a run gives a rejected reply, built by the same
    code (R-M15-5). Passes when `parse` accepts the first reply, warns when it accepts the
    repaired one, fails when it accepts neither. Also gives the first reply, None when the
    request failed."""
    name = output_type.__name__
    article = "an" if name[0] in "AEIOU" else "a"
    mode = model.structured_output.value
    schema = output_type.model_json_schema()
    messages = request_messages(system, payload, model, schema)
    first = await _send(label, key, model, backend, output_type, schema, messages, needs)
    if isinstance(first, DoctorCheck):
        return first, None
    error = _rejected(parse, first.content)
    if error is None:
        return _check(label, CheckStatus.PASS, f"{mode} output works ({works})"), first
    # R-M15-5: a run repairs a rejected reply once (llm/agent.py); so does the probe
    repaired = repair_messages(messages, first.content, rejection_errors(error))
    second = await _send(
        label, key, model, backend, output_type, schema, repaired, needs, repair_turn=True
    )
    if isinstance(second, DoctorCheck):
        return second, first
    error = _rejected(parse, second.content)
    if error is None:
        return _check(
            label,
            CheckStatus.WARN,
            f"{mode} output works after one repair turn ({works})",
            f"nothing to change for a run, which repairs the reply the same way; every structured "
            f"call on models.{key} may cost a second request",
        ), first
    first_error = error.errors()[0]
    where = ".".join(str(p) for p in first_error["loc"]) or "<root>"
    return _check(
        label,
        CheckStatus.FAIL,
        f"the server did not return the requested JSON ({mode}), even after one repair turn: "
        + _cut(f"not {article} {name}: {where}: {first_error['msg']}"),
        _fixes(key, model.structured_output)[1],
    ), first


def _rejected(parse: Callable[[str], object], content: str) -> ValidationError | None:
    try:
        parse(extract_json(content))
    except ValidationError as e:
        return e
    return None


async def _send(
    label: str,
    key: str,
    model: ModelConfig,
    backend: Backend,
    output_type: type[BaseModel],
    schema: dict[str, Any],
    messages: list[ChatMessage],
    needs: str,
    *,
    repair_turn: bool = False,
) -> ChatResponse | DoctorCheck:
    """The reply, or the failed check a run would also fail on: a reply cut at the output
    limit, or a backend error (no repair turn follows either, as in a run)."""
    name = output_type.__name__
    mode = model.structured_output.value
    request = build_request(key, model, output_type, schema, messages)
    try:
        return await backend.chat(request)
    except OutputTruncatedError:
        if request.max_tokens is None:  # no cap of ours: the server's own default cut the reply
            return _check(
                label,
                CheckStatus.FAIL,
                f"the {name} reply was cut by the server's default output limit",
                f"set models.{key}.max_output_tokens above the server's default: {needs}",
            )
        return _check(
            label,
            CheckStatus.FAIL,
            f"the {name} reply was cut at max_tokens={request.max_tokens}",
            f"raise models.{key}.max_output_tokens or unset it: {needs}",
        )
    except BackendError as e:
        # R-M13-11: the advice follows the cause, not only a rejected schema
        turn = " on the repair turn" if repair_turn else ""
        failed = f"{mode} request failed{turn}: {_cut(str(e))}"
        if isinstance(e, ContextOverflowError):
            fix = (
                "the request exceeds the model's context: raise the server's context length, "
                f"or set models.{key}.context_window to the server's real length; json_schema "
                "sends the schema out of band, json_object and none spell it into the prompt"
            )
        elif isinstance(e, TransientBackendError):
            fix = f"check the server logs; on a timeout raise backends.{model.backend}.timeout_s"
        elif repair_turn:  # the schema was accepted on the first turn: do not blame it (R-M15-21)
            fix = "check the model id and server logs"
        else:
            fix = _fixes(key, model.structured_output)[0]
        return _check(label, CheckStatus.FAIL, failed, fix)


async def _structured(
    label: str, key: str, model: ModelConfig, backend: Backend
) -> tuple[DoctorCheck, ChatResponse | None]:
    """R-M12-3: the real GateVerdict schema; passes only on a reply that parses as one. Also
    gives its first reply, which the model line reads the reasoning of (CRL-140)."""
    return await _probe(
        label,
        key,
        model,
        backend,
        GateVerdict,
        PROBE_SYSTEM,
        PROBE_PAYLOAD,
        GateVerdict.model_validate_json,
        works="GateVerdict",
        needs="a GateVerdict needs about 150 tokens plus any reasoning the model emits first",
    )


async def _auditor_schema(
    cfg: CorelataConfig, label: str, key: str, model: ModelConfig, backend: Backend
) -> DoctorCheck:
    """R-M13-1: the auditor's by-rule schema for the configured pack, the largest schema a run
    sends (one required property per rule); passes only on a reply that converts to an
    `AuditOutput`. On `none` it runs too: the schema is then spelled in the prompt."""
    try:
        pack = load_run_pack(cfg, None)
    except PackError as e:
        return _check(
            label,
            CheckStatus.FAIL,
            f"cannot build the AuditByRule schema: {_cut(str(e))}",
            "fix the pack check first",
        )
    refs = [u["ref"] for u in AUDIT_PROBE_UNITS]
    output_type = audit_output_type(pack, refs, AUDIT_PROBE_CLAIMS)
    draft, units = audit_probe_input(cfg.pipeline.evidence_quotes is not EvidenceQuotes.OFF)
    payload = auditor_payload(pack, draft, units, PROBE_PAYLOAD["value_statement"])
    rules = len(pack.rules)
    noun = "rule" if rules == 1 else "rules"
    check, _ = await _probe(
        label,
        key,
        model,
        backend,
        output_type,
        AUDIT_PROBE_SYSTEM,
        payload,
        lambda text: to_audit_output(output_type.model_validate_json(text), pack),
        works=f"AuditByRule, {rules} {noun}",
        needs=f"an AuditByRule needs about 60 tokens per rule ({rules} here) plus any reasoning "
        "the model emits first",
    )
    return check


async def _verifier_schema(
    cfg: CorelataConfig, label: str, key: str, model: ModelConfig, backend: Backend
) -> DoctorCheck:
    """CRL-145: the verifier's schema, `ClaimSupport`, sent as a run sends it; passes only on a
    reply that parses as one."""
    quoting = cfg.pipeline.evidence_quotes is not EvidenceQuotes.OFF
    check, _ = await _probe(
        label,
        key,
        model,
        backend,
        ClaimSupport,
        VERIFY_PROBE_SYSTEM,
        verify_probe_payload(quoting),
        ClaimSupport.model_validate_json,
        works="ClaimSupport",
        needs="a ClaimSupport needs about 80 tokens plus any reasoning the model emits first",
    )
    return check


async def _challenger_schema(
    label: str, key: str, model: ModelConfig, backend: Backend
) -> DoctorCheck:
    """CRL-280: the challenger's schema, `CounterCase`, sent as a run sends it; passes only on a
    reply that parses as one."""
    output_type = counter_case_type([u["ref"] for u in AUDIT_PROBE_UNITS])
    [judgment] = AUDIT_PROBE_DRAFT.key_judgments
    check, _ = await _probe(
        label,
        key,
        model,
        backend,
        output_type,
        CHALLENGE_PROBE_SYSTEM,
        challenger_payload(judgment, AUDIT_PROBE_DRAFT.claims, AUDIT_PROBE_UNITS),
        output_type.model_validate_json,
        works="CounterCase",
        needs="a CounterCase needs about 400 tokens plus any reasoning the model emits first",
    )
    return check


def _reported_window(backend: Backend, model_id: str) -> int | None:
    """The window the server reported for the model on /models (CRL-211), looked up as `_served`
    finds it; None for a server that reports none, or a backend kind that keeps none."""
    windows = getattr(backend, "reported_windows", None)
    if not isinstance(windows, dict):
        return None
    for name in (model_id, f"{model_id}:latest"):
        window = windows.get(name)
        if isinstance(window, int) and not isinstance(window, bool):
            return window
    return None


@dataclass(frozen=True)
class _WindowProbe:
    """What the window probe sent and got back (CRL-211): the filler words it sent, the reply's
    room (its max_tokens), and the markers missing from the reply with the server's prompt token
    count, or the error the request failed with."""

    words: int
    room: int
    ceiling: int  # the most room the probe gives this model, whatever its cap (CRL-240)
    missing: tuple[str, ...] = ()
    counted: int | None = None
    error: BackendError | None = None


def _window_fix(key: str, model: ModelConfig) -> str:
    return (
        f"raise the server's context window to models.{key}.context_window "
        f"({model.context_window}): Ollama OLLAMA_CONTEXT_LENGTH or a Modelfile's PARAMETER "
        "num_ctx, llama.cpp -c, vLLM --max-model-len; or lower "
        f"models.{key}.context_window to the server's window"
    )


async def _window(
    label: str,
    key: str,
    model: ModelConfig,
    backend: Backend,
    probing: bool,
    reasons: bool,
    probes: dict[tuple[str, int, int], _WindowProbe],
) -> DoctorCheck | None:
    """CRL-211: the `model <key> context window` line. A window the server reports is compared
    with the configured one and nothing is sent: such a server refuses a longer prompt rather
    than cut it. With none reported, and probing on for a model that answered its test
    completion, the marker probe, sent once per served id, window and reply room (more of it
    for a model that `reasons`, CRL-240). Otherwise no line."""
    model_id = model.name or key
    configured = model.context_window
    reported = _reported_window(backend, model_id)
    if reported is not None and reported >= configured:
        message = f"configured {configured}, server reports {reported}; not probed"
        return _check(label, CheckStatus.PASS, message)
    if reported is not None:
        return _check(
            label,
            CheckStatus.WARN,
            f"configured {configured}, server reports {reported}; not probed: the server refuses "
            f"or cuts a prompt over {reported} tokens",
            f"lower models.{key}.context_window to {reported}, or raise the server's context "
            "length (vLLM --max-model-len)",
        )
    if not probing:
        return None
    ceiling = _room_ceiling(model, reasons)
    seen = (model_id, configured, _reply_room(model, ceiling))
    if seen not in probes:
        probes[seen] = await _window_probe(key, model, backend, ceiling)
    return _window_check(label, key, model, probes[seen])


def _room_ceiling(model: ModelConfig, reasons: bool) -> int:
    """The most room the window probe gives the reply: WINDOW_REPLY_ROOM, or for a model that
    reasons WINDOW_REASONING_ROOM, at most a quarter of its window and at least
    WINDOW_REPLY_ROOM (CRL-240)."""
    if not reasons:
        return WINDOW_REPLY_ROOM
    return max(WINDOW_REPLY_ROOM, min(WINDOW_REASONING_ROOM, model.context_window // 4))


def _reply_room(model: ModelConfig, ceiling: int) -> int:
    """The window probe's max_tokens: the model's cap, at most `ceiling`."""
    return min(model.max_output_tokens or ceiling, ceiling)


async def _window_probe(
    key: str, model: ModelConfig, backend: Backend, ceiling: int
) -> _WindowProbe:
    """One request as a run sends it (the stages' builder, the model's mode and request_extra),
    no repair turn, and its own max_tokens: the reply's room, at most `ceiling`, so the prompt
    and the reply fit the window on a server that counts max_tokens against it (a departure from
    R-M12-3, R-CRL211-1). The prompt fills WINDOW_FILL of what is left, less the system prompt
    and the JSON around the filler at the model's bytes_per_token."""
    room = _reply_room(model, ceiling)
    markers = window_markers()
    schema = WindowEcho.model_json_schema()
    skeleton = request_messages(WINDOW_SYSTEM, window_payload(markers, 0), model, schema)
    overhead = estimate_tokens("".join(m.content for m in skeleton), model.bytes_per_token)
    words = max(0, int(WINDOW_FILL * (model.context_window - room)) - overhead)
    messages = request_messages(WINDOW_SYSTEM, window_payload(markers, words), model, schema)
    request = build_request(key, model, WindowEcho, schema, messages, max_tokens=room)
    try:
        reply = await backend.chat(request)
    except BackendError as e:
        return _WindowProbe(words, room, ceiling, error=e)
    missing = tuple(name for name in WINDOW_MARKERS if markers[name] not in reply.content)
    return _WindowProbe(words, room, ceiling, missing, reply.tokens_in)


def _markers(names: tuple[str, ...]) -> str:
    """`the start marker`, `the start and end markers`, `the start, middle and end markers`."""
    if len(names) == 1:
        return f"the {names[0]} marker"
    return f"the {', '.join(names[:-1])} and {names[-1]} markers"


def _window_check(label: str, key: str, model: ModelConfig, probe: _WindowProbe) -> DoctorCheck:
    configured = model.context_window
    sent = f"a prompt of {probe.words} words"
    if probe.error is not None:
        return _window_error(label, key, model, probe, probe.error)
    if not probe.missing:
        counted = (
            f"; the server counted {probe.counted} prompt tokens"
            if probe.counted is not None
            else ""
        )
        return _check(
            label,
            CheckStatus.PASS,
            f"configured {configured}: all three markers came back from {sent}{counted}",
        )
    if probe.counted is not None and probe.counted >= WINDOW_READ * probe.words:
        return _check(
            label,
            CheckStatus.WARN,
            f"the reply lacks {_markers(probe.missing)} of {sent}, though the server counted "
            f"{probe.counted} prompt tokens, about all of it: the model may have ignored the "
            "instruction, or the server may have cut the prompt after counting it",
            f"check that the server's window is at least models.{key}.context_window "
            f"({configured}): Ollama OLLAMA_CONTEXT_LENGTH or a Modelfile's PARAMETER num_ctx, "
            "llama.cpp -c, vLLM --max-model-len; and that the model follows instructions",
        )
    counted = (
        f"the server counted {probe.counted} prompt tokens: it cut the prompt"
        if probe.counted is not None
        else "the server reported no token count: it likely cut the prompt"
    )
    return _check(
        label,
        CheckStatus.FAIL,
        f"'{model.name or key}' did not see {_markers(probe.missing)} of {sent}, under the "
        f"configured {configured} tokens; {counted} to a smaller window",
        _window_fix(key, model),
    )


def _window_error(
    label: str, key: str, model: ModelConfig, probe: _WindowProbe, error: BackendError
) -> DoctorCheck:
    """A failed probe. An overflow is a failure: the server refused a prompt the configured window
    holds. Anything else leaves the window unchecked, a warning, since doctor's exit code gates
    the install, the hosted deploy and the air-gap test."""
    text = _cut(str(error))
    overflow = isinstance(error, ContextOverflowError) or (
        # newer llama.cpp: "the request exceeds the available context size", from a backend that
        # does not classify it, or inside a stream or with a 5xx (transient to a run, CRL-240)
        not isinstance(error, OutputTruncatedError) and "context size" in str(error).lower()
    )
    if overflow:
        return _check(
            label,
            CheckStatus.FAIL,
            f"a prompt of {probe.words} words, under the configured {model.context_window} "
            f"tokens, overflowed the server's context: {text}",
            _window_fix(key, model),
        )
    if isinstance(error, OutputTruncatedError):
        # a cap under the probe's ceiling is the operator's to raise; at the ceiling it is not
        if probe.room < probe.ceiling:
            fix = (
                f"raise models.{key}.max_output_tokens: the reply needs about 60 tokens plus any "
                "reasoning the model emits first"
            )
        elif probe.ceiling > WINDOW_REPLY_ROOM:  # CRL-240: a model doctor saw reason
            fix = (
                f"the reply needs about 60 tokens and the probe allows a model that reasons "
                f"{probe.ceiling} whatever max_output_tokens says; this one thought past them: "
                "check the server logs, or check the window with the model's thinking off "
                f"(models.{key}.request_extra, as for Qwen3 chat_template_kwargs: "
                "{enable_thinking: false}) and turn it back on"
            )
        else:
            fix = (
                f"the reply needs about 60 tokens and the probe allows {WINDOW_REPLY_ROOM} "
                "whatever max_output_tokens says; a model that reasons before it answers can "
                "spend them all: check the server logs"
            )
        return _check(
            label,
            CheckStatus.WARN,
            f"window not checked: the reply was cut at max_tokens={probe.room}",
            fix,
        )
    if isinstance(error, TransientBackendError):
        fix = (
            "check the server logs; on a timeout raise backends."
            f"{model.backend}.timeout_s: the probe's prompt is near the configured window"
        )
    elif "max_tokens" in str(error).lower():
        # CRL-240: the server refused the probe's own max_tokens, not the prompt
        fix = (
            f"the server refused the probe's max_tokens={probe.room}: set "
            f"models.{key}.max_output_tokens to the model's output limit when that is smaller "
            "(the probe sends the smaller of the two); a model that takes max_completion_tokens "
            "only (OpenAI's reasoning models) refuses max_tokens at any value, and its window "
            "cannot be probed: keep context_window at or under the provider's listed window"
        )
    else:
        fix = (
            "check the server logs: the server or a proxy in front of it refused a prompt near "
            "the configured window (a request body size limit, for one)"
        )
    return _check(label, CheckStatus.WARN, f"window not checked: {text}", fix)


async def _database(cfg: CorelataConfig) -> DoctorCheck:
    url = cfg.database.url()
    env = cfg.database.url_env
    if url is None:
        return _check(
            "database",
            CheckStatus.WARN,
            f"{env} is not set: needed by corelata worker and the queued commands, "
            "not by corelata run",
            f"set {env}=postgresql://user:password@host:5432/corelata",
        )
    try:
        state = await asyncio.to_thread(migration_state, url)
    except ConfigError as e:
        return _check("database", CheckStatus.FAIL, str(e), f"fix {env}")
    except DB_ERRORS as e:
        return _check(
            "database",
            CheckStatus.FAIL,
            str(connect_error(url, e)),
            "check the URL, the credentials and that Postgres is running",
        )
    if not state.up_to_date:
        return _check(
            "database",
            CheckStatus.FAIL,
            f"schema at revision {state.current or 'none'}, expected {state.head}",
            "run corelata migrate",
        )
    return _check("database", CheckStatus.PASS, f"{redact(url)} at revision {state.head}")


async def _qualifications(
    cfg: CorelataConfig, served: dict[str, list[str]], database: bool
) -> list[DoctorCheck]:
    """CRL-318: a line for the writer and one for the auditor: whether `corelata qualify` found
    the model the role runs now good enough. Reads the record and the servers' model lists, and
    sends no completion. Never fails doctor: reports are written either way."""
    records: dict[str, QualificationRecord] = {}
    unread = "no record can be read (see the database check)"
    if database:
        try:
            records = await _records(cfg)
        except Exception as e:  # noqa: BLE001
            database, unread = False, f"the record can't be read: {type(e).__name__}"

    def line(role: str, label: str) -> DoctorCheck:
        if not database:
            fix = "set up the database, then run corelata qualify"
            return _check(label, CheckStatus.WARN, f"not qualified: {unread}", fix)
        key = cfg.roles.model_for(role)
        model = cfg.models[key]
        qualified, message, fix = describe(
            records.get(role),
            key,
            model,
            served.get(model.backend),
            load_manifests()[JOB_OF[role]]["suite_version"],
        )
        status = CheckStatus.PASS if qualified else CheckStatus.WARN
        return _check(label, status, message, fix)

    def guarded(role: str) -> DoctorCheck:
        label = f"{role} qualification"
        try:
            return line(role, label)
        except Exception as e:  # noqa: BLE001 - a warning, where `_guard` would fail doctor
            why = f"not qualified: internal error: {type(e).__name__}: {e}"
            return _check(label, CheckStatus.WARN, why)

    # off the event loop: the suites' manifests are files
    return [await asyncio.to_thread(guarded, role) for role in JOB_OF]


async def _records(cfg: CorelataConfig) -> dict[str, QualificationRecord]:
    db = Database(database_url(cfg))
    try:
        async with db.session() as s:
            return await qualifications.latest(s)
    finally:
        await db.dispose()


def _storage(cfg: CorelataConfig) -> DoctorCheck:
    fix = (
        "fix storage (bucket, endpoint_url, keys)"
        if cfg.storage.kind == "s3"
        else "fix storage.path or its permissions"
    )
    try:
        build_storage(cfg.storage).check_writable()
    except ProbeLeftover as e:
        return _check(
            "storage",
            CheckStatus.WARN,
            f"{describe_storage(cfg.storage)} is writable, but {e}",
            f"let the storage keys delete objects (Corelata cleans up files with them), then "
            f"delete {e.key} by hand",
        )
    except StorageError as e:
        return _check("storage", CheckStatus.FAIL, str(e), fix)
    return _check("storage", CheckStatus.PASS, f"{describe_storage(cfg.storage)} is writable")


# A container engine leaves one of these at the root of a container's filesystem: Docker
# /.dockerenv, Podman /run/.containerenv. Tests point it elsewhere.
CONTAINER_MARKERS: tuple[Path, ...] = (Path("/.dockerenv"), Path("/run/.containerenv"))


def _in_container() -> bool:
    return any(marker.exists() for marker in CONTAINER_MARKERS)


def _audit_sink(cfg: CorelataConfig) -> DoctorCheck:
    """The access audit (CRL-291): its sink, the file's path and whether this user can write
    it, without creating or touching the file; a warning for stderr inside a container, whose
    log the container engine may cap or delete with the container."""
    if not cfg.audit.events:
        return _check("audit", CheckStatus.PASS, "audit.events is false: the access audit is off")
    if cfg.audit.sink == "stderr":
        if _in_container():
            return _check(
                "audit",
                CheckStatus.WARN,
                "sink stderr inside a container: stderr is kept only as long as the container's "
                "log, which the container engine may cap in size or delete with the container",
                "set audit: { sink: file } to append the events to audit/events.jsonl on the "
                "files volume (operator guide, The access audit log)",
            )
        return _check(
            "audit", CheckStatus.PASS, "sink stderr: each event goes to the API's standard error"
        )
    path = audit_file(cfg)
    if path is None:  # validate_config refuses this; said here all the same
        return _check(
            "audit",
            CheckStatus.FAIL,
            "sink file has no path: S3 storage has no files volume",
            "set audit.path",
        )
    where = f"sink file at {path}"
    # os.path.exists: False, not an error, for a path this user may not even look at
    existing = next(p for p in (path, *path.parents) if os.path.exists(p))
    if existing == path:
        if path.is_dir():
            problem = "a directory, not a file"
        elif os.access(path, os.W_OK):  # a file, or a device such as /dev/stderr
            return _check("audit", CheckStatus.PASS, f"{where}: writable")
        else:
            problem = "not writable by this user"
    elif existing.is_dir() and os.access(existing, os.W_OK | os.X_OK):
        return _check("audit", CheckStatus.PASS, f"{where}: writable; the first event creates it")
    else:
        problem = f"not writable: {existing} is not a directory this user can write"
    return _check(
        "audit",
        CheckStatus.FAIL,
        f"{where}: {problem}",
        "let the API's user (uid 10001 in the image) write the file and its directory, or set "
        "audit.path to a file it can write; the API does not start until it can",
    )


# The kernel's FIPS switch: 1 on a host in FIPS mode. A container reads its host's value.
FIPS_ENABLED = Path("/proc/sys/crypto/fips_enabled")


def _openssl_fips() -> bool | None:
    """Whether the OpenSSL this Python uses asks for FIPS algorithms; None when it cannot say."""
    try:
        from _hashlib import get_fips_mode
    except ImportError:  # a Python built without OpenSSL
        return None
    return bool(get_fips_mode())


def _fips() -> DoctorCheck:
    """FIPS mode (CRL-281): the host's, and whether this process's OpenSSL follows it. Says
    nothing about validation, and never fails: Corelata runs either way."""
    try:
        host = FIPS_ENABLED.read_text().strip() == "1"
    except OSError:  # no such switch: not Linux, or a kernel without it
        return _check("fips", CheckStatus.PASS, "this host does not report a FIPS mode")
    if not host:
        return _check("fips", CheckStatus.PASS, "the host is not in FIPS mode")
    follows = _openssl_fips()
    if follows:
        return _check(
            "fips", CheckStatus.PASS, "the host is in FIPS mode and Python's OpenSSL follows it"
        )
    return _check(
        "fips",
        CheckStatus.WARN,
        "the host is in FIPS mode, but "
        + (
            "this Python cannot say whether its OpenSSL follows it"
            if follows is None
            else "Python's OpenSSL does not follow it"
        ),
        "nothing to change in Corelata: its image has no FIPS provider. Tell your security "
        'officer (operator guide, section 13, "Hosts in FIPS mode")',
    )
