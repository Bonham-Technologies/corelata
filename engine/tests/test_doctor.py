import asyncio
import json
import os
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import yaml
from sqlalchemy.engine import make_url

from corelata.cli import main
from corelata.config import StructuredOutput, load_config
from corelata.doctor import (
    AUDIT_PROBE_CLAIMS,
    AUDIT_PROBE_DRAFT,
    AUDIT_PROBE_QUOTES,
    AUDIT_PROBE_SYSTEM,
    AUDIT_PROBE_UNITS,
    CHALLENGE_PROBE_SYSTEM,
    ERROR_CHARS,
    PING_SCHEMA,
    PROBE_PAYLOAD,
    PROBE_SYSTEM,
    VERIFY_PROBE_SYSTEM,
    audit_probe_input,
    run_doctor,
    verify_probe_payload,
)
from corelata.ingest import ocr
from corelata.llm.agent import AgentRunner, CallLog
from corelata.llm.openai_compat import OpenAICompatBackend
from corelata.llm.payload import parse_input, render_input
from corelata.llm.schema import strict_json_schema
from corelata.llm.types import (
    ChatMessage,
    ChatRequest,
    ChatResponse,
    ContextOverflowError,
    OutputTruncatedError,
    PermanentBackendError,
    TransientBackendError,
)
from corelata.prompts.library import PromptLibrary
from corelata.qualification import QualificationRecord
from corelata.quotes import quote_found
from corelata.schema import CheckStatus, ClaimSupport, GateVerdict
from corelata.stages.audit import auditor_payload
from corelata.stages.audit_schema import audit_output_type
from corelata.stages.challenge import challenger_payload, counter_case_type
from corelata.standards.loader import PACK_NAME_MAX_LENGTH, PACK_NAME_PATTERN, load_pack
from corelata.store import qualifications
from corelata.testing.fake_backend import FakeBackend
from corelata.testing.fake_openai import FakeOpenAIServer
from corelata.testing.https_stub import https_stub
from corelata.testing.postgres import create_test_database, drop_test_database
from corelata.testing.synthetic import chat_completion, synthetic_response


def _config(tmp_path, server_url, **extra):
    cfg = {
        "backends": {"local": {"base_url": server_url, "max_concurrency": 2, "timeout_s": 5}},
        "models": {"fake-model": {"backend": "local", "context_window": 4096}},
        "roles": {r: {"model": "fake-model"} for r in ("gate", "writer", "conveyor", "auditor")},
        "storage": {"path": str(tmp_path / "files")},
        **extra,
    }
    path = tmp_path / "corelata.yaml"
    path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    return path


def _by_name(report):
    return {c.name: c for c in report.checks}


@pytest.fixture
def server():
    with FakeOpenAIServer() as srv:
        yield srv


async def test_a_healthy_installation(tmp_path, server, monkeypatch, pg_url):
    monkeypatch.setenv("CORELATA_DATABASE_URL", pg_url)
    report = await run_doctor(_config(tmp_path, server.base_url))
    checks = _by_name(report)
    assert report.ok
    for name in (
        "config",
        "prompts",
        "pack",
        "pack names",
        "backend local",
        "model fake-model",
        "model fake-model auditor schema",
        "model fake-model context window",
        "database",
        "storage",
    ):
        assert checks[name].status is CheckStatus.PASS, (name, checks[name])
    assert checks["backend local"].message == "serves 1 model; fake-model → fake-model found"
    assert "icd203-base" in checks["pack"].message
    assert checks["model fake-model"].message == (
        "test completion succeeded; json_schema output works (GateVerdict); "
        "reasoning: absent under json_schema"
    )
    assert checks["model fake-model auditor schema"].message == (
        "json_schema output works (AuditByRule, 17 rules)"
    )
    names = [c.name for c in report.checks]
    assert names.index("model fake-model auditor schema") == names.index("model fake-model") + 1
    assert "0017" in checks["database"].message
    assert f":{make_url(pg_url).password}@" not in checks["database"].message  # redacted


async def test_model_not_served(tmp_path, server, monkeypatch):
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    path = _config(
        tmp_path,
        server.base_url,
        models={"big": {"backend": "local", "name": "other-model", "context_window": 4096}},
        roles={r: {"model": "big"} for r in ("gate", "writer", "conveyor", "auditor")},
    )
    report = await run_doctor(path)
    check = _by_name(report)["model big"]
    assert check.status is CheckStatus.FAIL and "not served" in check.message
    assert check.fix == "set models.big.name to a served id; see the server's model list"
    assert _by_name(report)["database"].status is CheckStatus.WARN
    assert "set CORELATA_DATABASE_URL" in _by_name(report)["database"].fix
    assert not report.ok


async def test_unreachable_backend(tmp_path):
    report = await run_doctor(_config(tmp_path, "http://127.0.0.1:9/v1"))
    check = _by_name(report)["backend local"]
    assert check.status is CheckStatus.FAIL and "fake-model" not in check.message
    assert "model fake-model" not in _by_name(report)


async def test_no_probe_skips_the_test_completions(tmp_path, server):
    report = await run_doctor(_config(tmp_path, server.base_url), probe=False)
    check = _by_name(report)["model fake-model"]
    assert check.status is CheckStatus.PASS and check.message == "served"
    assert "model fake-model auditor schema" not in _by_name(report)
    assert server.requests == []


async def test_failed_completion_is_reported(tmp_path, server):
    class Broken(FakeBackend):
        async def list_models(self):
            return ["fake-model"]

        async def chat(self, request):
            raise PermanentBackendError("quota")

    report = await run_doctor(
        _config(tmp_path, server.base_url), backends_factory=lambda cfg: {"local": Broken()}
    )
    check = _by_name(report)["model fake-model"]
    assert check.status is CheckStatus.FAIL and "quota" in check.message
    assert "model fake-model auditor schema" not in _by_name(report)  # no probe after a failed ping


async def test_structured_output_not_honoured(tmp_path, server):
    class Prose(FakeBackend):
        async def list_models(self):
            return ["fake-model"]

        async def chat(self, request):
            from corelata.llm.types import ChatResponse

            return ChatResponse(content="Sure! Here you go.")

    report = await run_doctor(
        _config(tmp_path, server.base_url), backends_factory=lambda cfg: {"local": Prose()}
    )
    check = _by_name(report)["model fake-model"]
    assert check.status is CheckStatus.FAIL and "did not return the requested JSON" in check.message
    assert check.fix == "set models.fake-model.structured_output to json_object or none"


async def test_database_states(tmp_path, server, monkeypatch, pg_admin):
    monkeypatch.setenv("CORELATA_DATABASE_URL", "postgresql://u:secret@127.0.0.1:9/x")
    report = await run_doctor(_config(tmp_path, server.base_url), probe=False)
    db_check = _by_name(report)["database"]
    assert db_check.status is CheckStatus.FAIL and "secret" not in db_check.message
    url = create_test_database(pg_admin)
    try:
        monkeypatch.setenv("CORELATA_DATABASE_URL", url)
        report = await run_doctor(_config(tmp_path, server.base_url), probe=False)
        assert _by_name(report)["database"].fix == "run corelata migrate"
    finally:
        drop_test_database(pg_admin, url)


# CRL-318: whether `corelata qualify` found the writer and the auditor good enough


def _tested(role: str, **kw) -> QualificationRecord:
    values = {
        "role": role,
        "at": datetime(2026, 12, 1, tzinfo=UTC),
        "model_key": "fake-model",
        "backend": "local",
        "model_id": "fake-model",
        "suite": "s",
        "suite_version": 1,
        "score": 18,
        "score_max": 19,
        "needed": 16,
        "floor": 0.8,
        "passed": True,
        "pack": "icd203-base 1.0",
        "corelata_version": "1",
    }
    return QualificationRecord(**{**values, **kw})


async def _qualification_lines(path, **kw):
    checks = _by_name(await run_doctor(path, probe=False, **kw))
    return checks["writer qualification"], checks["auditor qualification"]


async def test_the_qualification_lines_follow_the_newest_record_and_the_model(
    tmp_path, server, monkeypatch, db, pg_url
):
    monkeypatch.setenv("CORELATA_DATABASE_URL", pg_url)
    path = _config(tmp_path, server.base_url)
    for line in await _qualification_lines(path):
        assert line.status is CheckStatus.WARN and line.message == "not qualified: never tested"
        assert line.fix == "run corelata qualify"
    async with db.session() as s, s.begin():
        # an earlier failure, and a clock that has since gone back: the newest row counts
        await qualifications.add(s, [_tested("writer", passed=False, at=datetime.now(UTC))])
        await qualifications.add(s, [_tested("writer"), _tested("auditor", model_id="old-model")])
    server.requests.clear()
    writer, auditor = await _qualification_lines(path)
    assert writer.status is CheckStatus.PASS
    assert writer.message == "qualified 2026-12-01 on fake-model (18 of 19)"
    assert auditor.status is CheckStatus.WARN
    assert auditor.message.startswith("model changed since 2026-12-01: old-model on local")
    assert not [b for b in server.requests if "messages" in b]  # no completion is sent


async def test_a_server_that_cannot_be_asked_leaves_the_record_standing(
    tmp_path, monkeypatch, db, pg_url
):
    monkeypatch.setenv("CORELATA_DATABASE_URL", pg_url)
    async with db.session() as s, s.begin():
        await qualifications.add(s, [_tested("writer")])
    writer, _ = await _qualification_lines(_config(tmp_path, "http://127.0.0.1:9/v1"))
    assert writer.status is CheckStatus.PASS
    assert "the server could not be asked which model it runs now" in writer.message


async def test_without_a_readable_record_the_roles_are_not_qualified(
    tmp_path, server, monkeypatch, pg_url
):
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    path = _config(tmp_path, server.base_url)
    for line in await _qualification_lines(path):
        assert line.status is CheckStatus.WARN
        assert line.message == "not qualified: no record can be read (see the database check)"
    monkeypatch.setenv("CORELATA_DATABASE_URL", pg_url)

    async def broken(_s):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(qualifications, "latest", broken)
    for line in await _qualification_lines(path):
        assert line.message == "not qualified: the record can't be read: RuntimeError"


async def test_an_error_in_a_qualification_line_warns_and_never_fails(
    tmp_path, server, monkeypatch, db, pg_url
):
    monkeypatch.setenv("CORELATA_DATABASE_URL", pg_url)

    def broken():
        raise ValueError("bad manifest")

    monkeypatch.setattr("corelata.doctor.load_manifests", broken)
    for line in await _qualification_lines(_config(tmp_path, server.base_url)):
        assert line.status is CheckStatus.WARN
        assert line.message == "not qualified: internal error: ValueError: bad manifest"


async def test_a_backend_that_crashes_fails_only_its_check(tmp_path, server):
    class Crashing(FakeBackend):
        async def list_models(self):
            raise RuntimeError("kaput")

    report = await run_doctor(
        _config(tmp_path, server.base_url), backends_factory=lambda cfg: {"local": Crashing()}
    )
    checks = _by_name(report)
    assert checks["backend local"].status is CheckStatus.FAIL
    assert checks["backend local"].message == "internal error: RuntimeError: kaput"
    assert not report.ok
    assert "database" in checks and "storage" in checks


async def test_a_backend_that_fails_to_close_does_not_stop_the_others(tmp_path, server):
    class BadClose(FakeBackend):
        async def aclose(self):
            raise RuntimeError("cannot close")

    first, second = BadClose(), FakeBackend()
    report = await run_doctor(
        _config(tmp_path, server.base_url),
        probe=False,
        backends_factory=lambda cfg: {"a": first, "b": second},
    )
    assert second.closed
    assert "storage" in _by_name(report)


async def test_the_storage_check_runs_off_the_event_loop(tmp_path, server, monkeypatch):
    on_loop: list[bool] = []

    class Watched:
        def check_writable(self) -> None:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                on_loop.append(False)  # a worker thread: what we want
            else:
                on_loop.append(True)

    monkeypatch.setattr("corelata.doctor.build_storage", lambda cfg: Watched())
    report = await run_doctor(_config(tmp_path, server.base_url), probe=False)
    assert _by_name(report)["storage"].status is CheckStatus.PASS
    assert on_loop == [False]


async def test_config_prompts_and_pack_checks_run_off_the_event_loop(tmp_path, server, monkeypatch):
    """CRL-113: each reads files a customer may keep on a slow or network-mounted disk."""
    import corelata.doctor as doctor

    on_loop: dict[str, bool] = {}

    def watched(name, fn):
        def run(*args, **kwargs):
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                on_loop[name] = False  # a worker thread: what we want
            else:
                on_loop[name] = True
            return fn(*args, **kwargs)

        return run

    for name in ("load_config", "_prompts", "_pack", "_pack_names"):
        monkeypatch.setattr(doctor, name, watched(name, getattr(doctor, name)))
    report = await run_doctor(_config(tmp_path, server.base_url), probe=False)
    assert _by_name(report)["pack"].status is CheckStatus.PASS
    assert on_loop == {
        "load_config": False,
        "_prompts": False,
        "_pack": False,
        "_pack_names": False,
    }


async def test_storage_not_writable(tmp_path, server):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    path = _config(tmp_path, server.base_url, storage={"path": str(blocker / "sub")})
    report = await run_doctor(path, probe=False)
    assert _by_name(report)["storage"].status is CheckStatus.FAIL


async def test_pack_problems_are_reported(tmp_path, server):
    path = _config(tmp_path, server.base_url, standards={"default_profile": "nope"})
    report = await run_doctor(path, probe=False)
    check = _by_name(report)["pack"]
    assert check.status is CheckStatus.FAIL and "profile 'nope' not found" in check.message


async def test_invalid_config_stops_early(tmp_path):
    path = tmp_path / "corelata.yaml"
    path.write_text("backends: {}\nmodels: {}\n", encoding="utf-8")
    report = await run_doctor(path)
    assert [c.name for c in report.checks] == ["config"]
    assert report.checks[0].status is CheckStatus.FAIL and not report.ok


async def test_config_warnings_are_reported(tmp_path, server, monkeypatch):
    from corelata import doctor
    from corelata.config import ConfigIssue, load_config

    def with_warning(path):
        cfg, _ = load_config(path)
        return cfg, [ConfigIssue(level="warning", message="something to look at")]

    monkeypatch.setattr(doctor, "load_config", with_warning)
    report = await run_doctor(_config(tmp_path, server.base_url), probe=False)
    warn = [c for c in report.checks if c.name == "config" and c.status is CheckStatus.WARN]
    assert warn and warn[0].message == "something to look at" and report.ok


def test_cli_text_and_json(tmp_path, server, capsys, monkeypatch):
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    path = _config(tmp_path, server.base_url)
    assert main(["doctor", "--config", str(path), "--no-probe"]) == 0
    out = capsys.readouterr().out
    assert "PASS  backend local" in out and "WARN  database" in out
    assert "fix: set CORELATA_DATABASE_URL" in out
    assert main(["doctor", "--config", str(path), "--json", "--no-probe"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is True and data["checks"][0]["name"] == "config"
    bad = _config(tmp_path, "http://127.0.0.1:9/v1")
    assert main(["doctor", "--config", str(bad), "--no-probe"]) == 1


async def test_an_unexpected_error_fails_one_check_and_the_rest_still_run(
    tmp_path, server, monkeypatch
):
    def boom(*_a, **_k):
        raise RuntimeError("kaput")

    monkeypatch.setattr("corelata.doctor.load_run_pack", boom)
    monkeypatch.setattr("corelata.doctor.migration_state", boom)
    monkeypatch.setenv("CORELATA_DATABASE_URL", "postgresql://u:p@127.0.0.1:9/x")
    report = await run_doctor(_config(tmp_path, server.base_url), probe=False)
    checks = _by_name(report)
    assert checks["pack"].status is CheckStatus.FAIL
    assert checks["pack"].message == "internal error: RuntimeError: kaput"
    assert checks["database"].status is CheckStatus.FAIL and "kaput" in checks["database"].message
    assert checks["model fake-model"].status is CheckStatus.PASS
    assert checks["storage"].status is CheckStatus.PASS and not report.ok


async def test_coglossa_not_configured_is_a_pass(tmp_path, server, monkeypatch):
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    report = await run_doctor(_config(tmp_path, server.base_url), probe=False)
    check = _by_name(report)["coglossa"]
    assert check.status is CheckStatus.PASS and "not configured" in check.message


async def test_coglossa_reachable_and_unreachable(tmp_path, server, monkeypatch):
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    path = _config(
        tmp_path, server.base_url, integrations={"coglossa": {"base_url": "http://coglossa.test"}}
    )
    ok = httpx.MockTransport(lambda r: httpx.Response(200, json={"status": "ok", "version": "1"}))
    report = await run_doctor(path, probe=True, coglossa_transport=ok)
    assert _by_name(report)["coglossa"].status is CheckStatus.PASS

    def down(request):
        raise httpx.ConnectError("refused")

    report = await run_doctor(path, probe=True, coglossa_transport=httpx.MockTransport(down))
    check = _by_name(report)["coglossa"]
    assert check.status is CheckStatus.FAIL and "cannot reach" in check.message
    report = await run_doctor(path, probe=False, coglossa_transport=httpx.MockTransport(down))
    assert _by_name(report)["coglossa"].status is CheckStatus.PASS  # no probe: configured only


async def test_coglossa_missing_key_variable_fails(tmp_path, server, monkeypatch):
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    monkeypatch.delenv("COGLOSSA_KEY", raising=False)
    path = _config(
        tmp_path,
        server.base_url,
        integrations={
            "coglossa": {"base_url": "http://coglossa.test", "api_key_env": "COGLOSSA_KEY"}
        },
    )
    report = await run_doctor(path, probe=False)
    # load_config rejects an unset key variable, so doctor reports it as the config failure.
    assert report.checks[0].name == "config" and report.checks[0].status is CheckStatus.FAIL
    assert "COGLOSSA_KEY" in report.checks[0].message


def _coglossa_config(tmp_path, server):
    return _config(
        tmp_path,
        server.base_url,
        integrations={
            "coglossa": {"base_url": "http://coglossa.test", "api_key_env": "COGLOSSA_KEY"}
        },
    )


async def test_coglossa_probe_sends_the_key_to_the_health_path(tmp_path, server, monkeypatch):
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    monkeypatch.setenv("COGLOSSA_KEY", "s3cret")
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"status": "ok"})

    path = _coglossa_config(tmp_path, server)
    report = await run_doctor(path, probe=True, coglossa_transport=httpx.MockTransport(handler))
    assert _by_name(report)["coglossa"].status is CheckStatus.PASS
    assert [r.url.path for r in seen] == ["/api/health"]
    assert seen[0].headers["Authorization"] == "Bearer s3cret"


async def test_coglossa_rejected_key_fails(tmp_path, server, monkeypatch):
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    monkeypatch.setenv("COGLOSSA_KEY", "wrong")
    transport = httpx.MockTransport(lambda r: httpx.Response(401))
    report = await run_doctor(
        _coglossa_config(tmp_path, server), probe=True, coglossa_transport=transport
    )
    check = _by_name(report)["coglossa"]
    assert check.status is CheckStatus.FAIL and "rejected the key" in check.message
    assert "COGLOSSA_KEY" in check.message


async def test_coglossa_empty_key_variable_fails_without_a_request(tmp_path, server, monkeypatch):
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    monkeypatch.setenv("COGLOSSA_KEY", "")
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200)

    report = await run_doctor(
        _coglossa_config(tmp_path, server),
        probe=True,
        coglossa_transport=httpx.MockTransport(handler),
    )
    check = _by_name(report)["coglossa"]
    assert check.status is CheckStatus.FAIL and "COGLOSSA_KEY is empty" in check.message
    assert calls == []


async def test_unaddressable_pack_directories_are_a_warning(tmp_path, server):
    packs = tmp_path / "packs"
    for name in ("Customer_A", "team-east", "2nd.draft"):
        (packs / name).mkdir(parents=True)
        (packs / name / "pack.yaml").write_text(
            yaml.safe_dump({"name": "team-east", "version": "1.0", "extends": "icd203-base"}),
            encoding="utf-8",
        )
    path = _config(tmp_path, server.base_url, standards={"packs_dir": str(packs)})
    report = await run_doctor(path, probe=False)
    check = _by_name(report)["pack names"]
    assert check.status is CheckStatus.WARN
    assert "2nd.draft, Customer_A" in check.message and "team-east" not in check.message
    assert "lowercase letters, digits and hyphens" in check.fix
    assert report.ok  # a warning does not fail the installation


async def test_over_long_pack_names_are_a_warning_with_the_shared_rules(tmp_path, server):
    assert PACK_NAME_MAX_LENGTH == 100  # the API route's max_length
    packs = tmp_path / "packs"
    too_long = "a" * (PACK_NAME_MAX_LENGTH + 1)
    for name in (too_long, "b" * PACK_NAME_MAX_LENGTH):
        (packs / name).mkdir(parents=True)
        (packs / name / "pack.yaml").write_text(
            yaml.safe_dump({"name": "x", "version": "1.0", "extends": "icd203-base"}),
            encoding="utf-8",
        )
    path = _config(tmp_path, server.base_url, standards={"packs_dir": str(packs)})
    report = await run_doctor(path, probe=False)
    check = _by_name(report)["pack names"]
    assert check.status is CheckStatus.WARN
    assert check.message == f"1 pack directory cannot be addressed through the API: {too_long}"
    assert PACK_NAME_PATTERN.pattern in check.fix
    assert f"at most {PACK_NAME_MAX_LENGTH} characters" in check.fix
    assert report.ok


ROLES = ("gate", "writer", "conveyor", "auditor")


def _one_model(tmp_path, server, name, **model):
    return _config(
        tmp_path,
        server.base_url,
        models={"m": {"backend": "local", "name": name, "context_window": 4096, **model}},
        roles={r: {"model": "m"} for r in ROLES},
    )


async def test_the_backend_check_counts_the_served_models_and_names_only_the_configured(
    tmp_path, server, monkeypatch
):
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    served = [f"vendor{i}/model-{i}" for i in range(466)]
    served += ["openai/gpt-4.1-mini", "google/gemini-2.5-flash"]
    path = _config(
        tmp_path,
        server.base_url,
        models={
            "writer-model": {
                "backend": "local",
                "name": "openai/gpt-4.1-mini",
                "context_window": 4096,
            },
            "auditor-model": {
                "backend": "local",
                "name": "google/gemini-2.5-flash",
                "context_window": 4096,
            },
        },
        roles={
            "gate": {"model": "writer-model"},
            "writer": {"model": "writer-model"},
            "conveyor": {"model": "auditor-model"},
            "auditor": {"model": "auditor-model"},
        },
    )
    report = await run_doctor(
        path, probe=False, backends_factory=lambda cfg: {"local": FakeBackend(models=tuple(served))}
    )
    check = _by_name(report)["backend local"]
    assert check.status is CheckStatus.PASS
    assert check.message == (
        "serves 468 models; auditor-model → google/gemini-2.5-flash found; "
        "writer-model → openai/gpt-4.1-mini found"  # config order (the test's YAML sorts keys)
    )
    assert "vendor" not in check.message  # the served list is never printed


async def test_a_missing_model_suggests_at_most_five_served_ids_with_its_prefix(
    tmp_path, server, monkeypatch
):
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    served = (
        "openai/o3",
        "openai/gpt-4.1-mini",
        "openai/gpt-4o",
        "openai/gpt-5",
        "openai/gpt-4.1",
        "openai/o4-mini",
        "google/gemini-2.5-flash",
        "phi4-mini:3.8b",
    )

    async def fix_for(name):
        report = await run_doctor(
            _one_model(tmp_path, server, name),
            probe=False,
            backends_factory=lambda cfg: {"local": FakeBackend(models=served)},
        )
        assert _by_name(report)["backend local"].message == f"serves 8 models; m → {name} missing"
        check = _by_name(report)["model m"]
        assert check.status is CheckStatus.FAIL
        assert check.message == f"'{name}' is not served by backend local"
        return check.fix

    assert await fix_for("openai/gpt-4.1-mni") == (
        "set models.m.name to a served id, such as: openai/gpt-4.1, openai/gpt-4.1-mini, "
        "openai/gpt-4o, openai/gpt-5, openai/o3"
    )
    assert await fix_for("phi4-mini") == "set models.m.name to a served id, such as: phi4-mini:3.8b"
    assert await fix_for("mistral-small") == (
        "set models.m.name to a served id; see the server's model list"
    )


async def test_the_suggestions_ignore_case_and_keep_their_order(tmp_path, server, monkeypatch):
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    served = ("Qwen/Qwen3-32B-Instruct", "qwen/qwen3-8b", "QWEN/qwq-32b", "openai/gpt-4o")

    async def fix_for(name):
        report = await run_doctor(
            _one_model(tmp_path, server, name),
            probe=False,
            backends_factory=lambda cfg: {"local": FakeBackend(models=served)},
        )
        return _by_name(report)["model m"].fix

    expected = (
        "set models.m.name to a served id, such as: QWEN/qwq-32b, Qwen/Qwen3-32B-Instruct, "
        "qwen/qwen3-8b"  # sorted as before (R-M12-2): by code point, so capitals first
    )
    assert await fix_for("qwen/qwen3-32b") == expected
    assert await fix_for("QWEN/Qwen3-32b") == expected
    assert await fix_for("OpenAI/gpt-4.1") == (
        "set models.m.name to a served id, such as: openai/gpt-4o"
    )


async def test_a_base_url_with_a_query_fails_the_config_check(tmp_path, server):
    path = _config(tmp_path, server.base_url + "?key=abc")
    report = await run_doctor(path)
    [check] = report.checks
    assert check.name == "config" and check.status is CheckStatus.FAIL and not report.ok
    assert "backends.local.base_url: Value error, must not contain a query string" in check.message
    assert "give a key with api_key_env" in check.message


async def test_the_structured_probe_sends_the_gate_verdict_schema_a_run_sends(
    tmp_path, server, monkeypatch
):
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    report = await run_doctor(_config(tmp_path, server.base_url))
    assert _by_name(report)["model fake-model"].status is CheckStatus.PASS
    probe = server.requests[1]  # the ping, the gate probe, then the auditor probe
    response_format = probe["response_format"]
    assert response_format["type"] == "json_schema"
    assert response_format["json_schema"]["name"] == "GateVerdict"
    assert response_format["json_schema"]["schema"] == strict_json_schema(
        GateVerdict.model_json_schema()
    )
    assert "max_tokens" not in probe  # the model sets none, as in a run
    assert [m["content"] for m in probe["messages"]] == [PROBE_SYSTEM, render_input(PROBE_PAYLOAD)]
    assert len(PROBE_SYSTEM.splitlines()) == 2


def _is_strict(node) -> bool:
    """OpenAI's strict subset: every object lists every property as required and forbids extra
    properties, and no node carries a default."""
    if isinstance(node, list):
        return all(_is_strict(n) for n in node)
    if not isinstance(node, dict):
        return True
    if "default" in node:
        return False
    props = node.get("properties")
    if isinstance(props, dict) and (
        node.get("additionalProperties") is not False
        or node.get("required") != list(props)
        or not all(_is_strict(p) for p in props.values())
    ):
        return False
    return all(_is_strict(v) for k, v in node.items() if k != "properties")


def _strict_openai(request: httpx.Request) -> httpx.Response:
    """A server that validates `json_schema` response formats as OpenAI does (CRL-27)."""
    if request.url.path.endswith("/models"):
        return httpx.Response(200, json={"object": "list", "data": [{"id": "fake-model"}]})
    body = json.loads(request.content)
    response_format = body.get("response_format") or {}
    if response_format.get("type") == "json_schema":
        spec = response_format["json_schema"]
        if not _is_strict(spec["schema"]):
            message = (
                f"Invalid schema for response_format '{spec['name']}': In context=(), "
                "'required' is required to be supplied and to be an array including every key "
                "in properties. " + "Missing a key. " * 30
            )
            error = {"error": {"code": "invalid_json_schema", "message": message}}
            return httpx.Response(400, json=error)
    content = json.dumps(synthetic_response(parse_input(body["messages"])))
    return httpx.Response(200, json=chat_completion(content))


def _strict_backend() -> OpenAICompatBackend:
    return OpenAICompatBackend(
        "local", "http://strict.test/v1", transport=httpx.MockTransport(_strict_openai)
    )


async def test_against_a_strict_server_the_probe_passes_exactly_when_a_gate_call_does(
    tmp_path, server, monkeypatch
):
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    path = _config(tmp_path, server.base_url)
    cfg, _ = load_config(path)

    async def gate_call() -> GateVerdict:
        backend = _strict_backend()
        runner = AgentRunner(cfg, {"local": backend}, PromptLibrary(), CallLog())
        try:
            return await runner.run(
                role="gate",
                model_key="fake-model",
                prompt_id="gate",
                prompt_vars={"mode": "verify", "tone": ""},
                payload=PROBE_PAYLOAD,
                output_type=GateVerdict,
            )
        finally:
            await backend.aclose()

    def doctor():
        return run_doctor(path, backends_factory=lambda c: {"local": _strict_backend()})

    assert isinstance(await gate_call(), GateVerdict)
    checks = _by_name(await doctor())
    check = checks["model fake-model"]
    assert check.status is CheckStatus.PASS, check
    assert checks["model fake-model auditor schema"].status is CheckStatus.PASS  # strict as well

    # CRL-27: when the stages sent a schema the server rejects, the ping probe still passed
    # (its schema has no optional field); the GateVerdict probe fails together with the run.
    monkeypatch.setattr("corelata.llm.openai_compat.strict_json_schema", lambda schema: schema)
    assert _is_strict(PING_SCHEMA)
    with pytest.raises(PermanentBackendError, match="invalid_json_schema"):
        await gate_call()
    checks = _by_name(await doctor())
    assert checks["model fake-model auditor schema"].status is CheckStatus.FAIL
    check = checks["model fake-model"]
    assert check.status is CheckStatus.FAIL
    head = "test completion succeeded; json_schema request failed: "
    assert check.message.startswith(head + "local: HTTP 400: ")
    assert "invalid_json_schema" in check.message and check.message.endswith("…")
    assert len(check.message) == len(head) + ERROR_CHARS  # the server's text, cut to 200
    assert check.fix == "set models.fake-model.structured_output to json_object or none"


async def test_json_that_is_not_a_gate_verdict_fails_the_probe(tmp_path, server):
    class OkOnly(FakeBackend):
        async def chat(self, request):
            self.requests.append(request)
            return ChatResponse(content='{"ok": true}')

    report = await run_doctor(
        _config(tmp_path, server.base_url), backends_factory=lambda cfg: {"local": OkOnly()}
    )
    check = _by_name(report)["model fake-model"]
    assert check.status is CheckStatus.FAIL
    assert check.message.endswith(
        "the server did not return the requested JSON (json_schema), even after one repair "
        "turn: not a GateVerdict: supported: Field required"
    )
    assert check.fix == "set models.fake-model.structured_output to json_object or none"
    audit = _by_name(report)["model fake-model auditor schema"]
    assert audit.status is CheckStatus.FAIL
    assert audit.message == (
        "the server did not return the requested JSON (json_schema), even after one repair "
        "turn: not an AuditByRule: findings: Field required"
    )
    assert audit.fix == "set models.fake-model.structured_output to json_object or none"


async def test_a_probe_cut_at_max_tokens_says_to_raise_the_limit(tmp_path, server):
    path = _config(
        tmp_path,
        server.base_url,
        models={"fake-model": {"backend": "local", "context_window": 4096, "max_output_tokens": 1}},
    )
    checks = _by_name(await run_doctor(path))  # the fake cuts max_tokens=1
    check = checks["model fake-model"]
    assert check.status is CheckStatus.FAIL
    assert check.message == (
        "test completion succeeded; the GateVerdict reply was cut at max_tokens=1"
    )
    assert check.fix == (
        "raise models.fake-model.max_output_tokens or unset it: a GateVerdict needs about 150 "
        "tokens plus any reasoning the model emits first"
    )
    audit = checks["model fake-model auditor schema"]
    assert audit.status is CheckStatus.FAIL
    assert audit.message == "the AuditByRule reply was cut at max_tokens=1"
    window = checks["model fake-model context window"]  # CRL-211: its reply room is the cap
    assert window.status is CheckStatus.WARN
    assert window.message == "window not checked: the reply was cut at max_tokens=1"
    assert audit.fix == (
        "raise models.fake-model.max_output_tokens or unset it: an AuditByRule needs about 60 "
        "tokens per rule (17 here) plus any reasoning the model emits first"
    )


async def test_the_probe_sends_no_cap_when_the_model_has_none(tmp_path, server, monkeypatch):
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    backend = FakeBackend()
    report = await run_doctor(
        _config(tmp_path, server.base_url), backends_factory=lambda cfg: {"local": backend}
    )
    assert _by_name(report)["model fake-model"].status is CheckStatus.PASS
    ping, gate, audit, window = backend.requests
    assert gate.schema_name == "GateVerdict" and gate.max_tokens is None
    assert audit.schema_name == "AuditByRule" and audit.max_tokens is None


async def test_a_json_object_model_that_returns_the_wrong_json_is_told_to_use_none(tmp_path):
    class OkOnly(FakeBackend):
        async def chat(self, request):
            self.requests.append(request)
            return ChatResponse(content='{"ok": true}')

    path = _config(
        tmp_path,
        "http://unused.test/v1",
        models={
            "fake-model": {
                "backend": "local",
                "context_window": 4096,
                "structured_output": "json_object",
            }
        },
    )
    report = await run_doctor(path, backends_factory=lambda cfg: {"local": OkOnly()})
    check = _by_name(report)["model fake-model"]
    assert check.status is CheckStatus.FAIL
    assert check.fix == (
        "set models.fake-model.structured_output to none, or pick a model that follows a "
        "JSON schema"
    )


async def test_a_model_served_as_latest_counts_as_found(tmp_path, server):
    path = _config(
        tmp_path,
        server.base_url,
        models={"m": {"backend": "local", "name": "phi4-mini", "context_window": 4096}},
        roles={r: {"model": "m"} for r in ("gate", "writer", "conveyor", "auditor")},
    )
    served = FakeBackend(models=("phi4-mini:latest",))
    report = await run_doctor(path, probe=False, backends_factory=lambda cfg: {"local": served})
    checks = _by_name(report)
    assert checks["backend local"].message == "serves 1 model; m → phi4-mini found"
    assert checks["model m"].status is CheckStatus.PASS and checks["model m"].message == "served"


def _most_properties(node) -> int:
    """The largest `properties` object anywhere in a JSON schema."""
    if isinstance(node, list):
        return max((_most_properties(n) for n in node), default=0)
    if not isinstance(node, dict):
        return 0
    own = len(node["properties"]) if isinstance(node.get("properties"), dict) else 0
    return max([own, *(_most_properties(v) for v in node.values())])


class SchemaSizeLimit(FakeBackend):
    """A server that rejects a `json_schema` request whose largest object has more than `limit`
    properties, as some servers limit schema size (CRL-31)."""

    limit = 10

    async def chat(self, request):
        if request.structured_output is StructuredOutput.JSON_SCHEMA:
            size = _most_properties(request.json_schema)
            if size > self.limit:
                self.requests.append(request)
                raise PermanentBackendError(
                    f"local: HTTP 400: response_format schema has an object with {size} "
                    f"properties; at most {self.limit} are supported"
                )
        return await super().chat(request)


async def test_a_schema_size_limit_fails_the_auditor_probe_and_not_the_gate_probe(
    tmp_path, server, monkeypatch
):
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    assert len(GateVerdict.model_json_schema()["properties"]) <= SchemaSizeLimit.limit
    path = _config(tmp_path, server.base_url)
    report = await run_doctor(path, backends_factory=lambda cfg: {"local": SchemaSizeLimit()})
    checks = _by_name(report)
    gate = checks["model fake-model"]
    assert gate.status is CheckStatus.PASS
    assert gate.message == (
        "test completion succeeded; json_schema output works (GateVerdict); "
        "reasoning: absent under json_schema"
    )
    audit = checks["model fake-model auditor schema"]
    assert audit.status is CheckStatus.FAIL and not report.ok
    assert audit.message == (
        "json_schema request failed: local: HTTP 400: response_format schema has an object "
        "with 17 properties; at most 10 are supported"
    )
    assert audit.fix == "set models.fake-model.structured_output to json_object or none"
    path = _config(  # the fix works: json_object sends no schema for the server to reject
        tmp_path,
        server.base_url,
        models={
            "fake-model": {
                "backend": "local",
                "context_window": 4096,
                "structured_output": "json_object",
            }
        },
    )
    report = await run_doctor(path, backends_factory=lambda cfg: {"local": SchemaSizeLimit()})
    audit = _by_name(report)["model fake-model auditor schema"]
    assert audit.status is CheckStatus.PASS
    assert audit.message == "json_object output works (AuditByRule, 17 rules)"


async def test_long_listing_and_ping_errors_are_cut_to_error_chars(tmp_path, server):
    long = "upstream says: " + "y" * 5000

    class Unlisted(FakeBackend):
        async def list_models(self):
            raise TransientBackendError(long)

    class Unanswering(FakeBackend):
        async def chat(self, request):
            raise PermanentBackendError(long)

    path = _config(tmp_path, server.base_url)
    report = await run_doctor(path, backends_factory=lambda cfg: {"local": Unlisted()})
    check = _by_name(report)["backend local"]
    assert check.message == "unreachable: " + long[: ERROR_CHARS - 1] + "…"
    report = await run_doctor(path, backends_factory=lambda cfg: {"local": Unanswering()})
    check = _by_name(report)["model fake-model"]
    assert check.message == "test completion failed: " + long[: ERROR_CHARS - 1] + "…"
    assert check.fix == "check the model id and server logs"


async def test_the_auditor_probe_sends_the_by_rule_schema_a_run_sends(
    tmp_path, server, monkeypatch
):
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    report = await run_doctor(_config(tmp_path, server.base_url))
    assert _by_name(report)["model fake-model auditor schema"].status is CheckStatus.PASS
    ping, gate, audit, window = server.requests  # CRL-211: the window probe comes last
    assert gate["response_format"]["json_schema"]["name"] == "GateVerdict"
    assert window["response_format"]["json_schema"]["name"] == "WindowEcho"
    pack = load_pack("icd203-base")
    refs = [u["ref"] for u in AUDIT_PROBE_UNITS]
    want = audit_output_type(pack, refs, AUDIT_PROBE_CLAIMS).model_json_schema()
    response_format = audit["response_format"]
    assert response_format["type"] == "json_schema"
    assert response_format["json_schema"]["name"] == "AuditByRule"
    assert response_format["json_schema"]["schema"] == strict_json_schema(want)
    assert len(want["$defs"]["AuditFindings"]["required"]) == 17  # one property per rule
    assert "max_tokens" not in audit  # the model sets none, as in a run
    payload = auditor_payload(
        pack, AUDIT_PROBE_DRAFT, AUDIT_PROBE_UNITS, PROBE_PAYLOAD["value_statement"]
    )
    assert [m["content"] for m in audit["messages"]] == [AUDIT_PROBE_SYSTEM, render_input(payload)]
    assert len(AUDIT_PROBE_SYSTEM.splitlines()) == 2
    cited = sorted({r for c in AUDIT_PROBE_DRAFT.claims for r in c.evidence})
    assert cited == refs and [c.id for c in AUDIT_PROBE_DRAFT.claims] == AUDIT_PROBE_CLAIMS


async def test_with_evidence_quotes_the_auditor_probe_sends_quotes_a_run_sends(
    tmp_path, server, monkeypatch
):
    """CRL-93: the probe's draft quotes its units and each cited unit carries its quotes, the
    shape `stages.audit.cited_unit_payload` gives a run; the synthetic model still passes."""
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    path = _config(tmp_path, server.base_url, pipeline={"evidence_quotes": "required"})
    report = await run_doctor(path)
    assert _by_name(report)["model fake-model auditor schema"].status is CheckStatus.PASS
    audit = server.requests[-2]  # the window probe (CRL-211) comes after it
    draft, units = audit_probe_input(True)
    assert all(len(c.quotes) == 1 for c in draft.claims)
    assert [u["quotes"] for u in units] == [
        [{"claim_id": "c1", "text": AUDIT_PROBE_QUOTES["c1"]["text"]}],
        [{"claim_id": "c2", "text": AUDIT_PROBE_QUOTES["c2"]["text"]}],
    ]
    for c in draft.claims:  # the probe's quotes are faithful: the engine would pass them
        unit = next(u for u in units if u["ref"] == c.evidence[0])
        assert quote_found(c.quotes[0].text, unit["text"])
    payload = auditor_payload(
        load_pack("icd203-base"), draft, units, PROBE_PAYLOAD["value_statement"]
    )
    assert audit["messages"][1]["content"] == render_input(payload)
    assert audit_probe_input(False) == (AUDIT_PROBE_DRAFT, AUDIT_PROBE_UNITS)


async def test_only_the_auditors_model_gets_the_auditor_probe(tmp_path, server, monkeypatch):
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    path = _config(
        tmp_path,
        server.base_url,
        models={
            "a": {"backend": "local", "context_window": 4096},
            "b": {"backend": "local", "context_window": 4096},
        },
        roles={
            "gate": {"model": "a"},
            "writer": {"model": "a"},
            "conveyor": {"model": "a"},
            "auditor": {"model": "b"},
        },
    )
    backend = FakeBackend(models=("a", "b"))
    report = await run_doctor(path, backends_factory=lambda cfg: {"local": backend})
    names = [c.name for c in report.checks if c.name.startswith("model ")]
    assert names == [
        "model a",
        "model a context window",
        "model b",
        "model b auditor schema",
        "model b context window",
    ]
    assert [r.schema_name for r in backend.requests if r.model == "b"] == [
        "Ping",
        "GateVerdict",
        "AuditByRule",
        "WindowEcho",
    ]


async def test_a_none_model_gets_the_auditor_probe_with_the_schema_after_the_input(tmp_path):
    backend = FakeBackend()
    path = _config(
        tmp_path,
        "http://unused.test/v1",
        models={
            "fake-model": {"backend": "local", "context_window": 4096, "structured_output": "none"}
        },
    )
    report = await run_doctor(path, backends_factory=lambda cfg: {"local": backend})
    checks = _by_name(report)
    assert checks["model fake-model"].message == (  # no gate probe: the ping's reply tells
        "test completion succeeded; reasoning: absent under none"
    )
    audit = checks["model fake-model auditor schema"]
    assert audit.status is CheckStatus.PASS
    assert audit.message == "none output works (AuditByRule, 17 rules)"
    ping, probe, window = backend.requests
    assert window.schema_name == "WindowEcho"
    assert probe.schema_name == "AuditByRule" and probe.structured_output is StructuredOutput.NONE
    # CRL-247: spelled out after the input, as a run's auditor request has it
    assert "matches this JSON Schema" in probe.messages[1].content
    assert '"AuditFindings"' in probe.messages[1].content
    assert "JSON Schema" not in probe.messages[0].content


async def test_a_none_model_that_returns_the_wrong_json_is_told_to_pick_another(tmp_path):
    class OkOnly(FakeBackend):
        async def chat(self, request):
            self.requests.append(request)
            return ChatResponse(content='{"ok": true}')

    path = _config(
        tmp_path,
        "http://unused.test/v1",
        models={
            "fake-model": {"backend": "local", "context_window": 4096, "structured_output": "none"}
        },
    )
    report = await run_doctor(path, backends_factory=lambda cfg: {"local": OkOnly()})
    audit = _by_name(report)["model fake-model auditor schema"]
    assert audit.status is CheckStatus.FAIL
    assert audit.message == (
        "the server did not return the requested JSON (none), even after one repair turn: "
        "not an AuditByRule: findings: Field required"
    )
    assert audit.fix == "pick a model that follows a JSON schema given in the prompt"


async def test_a_pack_that_does_not_load_fails_the_auditor_probe(tmp_path, server, monkeypatch):
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    path = _config(tmp_path, server.base_url, standards={"default_profile": "nope"})
    report = await run_doctor(path)
    audit = _by_name(report)["model fake-model auditor schema"]
    assert audit.status is CheckStatus.FAIL
    assert audit.message.startswith("cannot build the AuditByRule schema: ")
    assert "profile 'nope' not found" in audit.message
    assert audit.fix == "fix the pack check first"
    assert _by_name(report)["model fake-model"].status is CheckStatus.PASS


def _failing_auditor_probe(error):
    class Failing(FakeBackend):
        async def chat(self, request):
            if request.schema_name == "AuditByRule":
                self.requests.append(request)
                raise error
            return await super().chat(request)

    return Failing()


async def _auditor_checks(tmp_path, error, **model):
    cfg = {"backend": "local", "context_window": 4096, **model}
    path = _config(tmp_path, "http://unused.test/v1", models={"fake-model": cfg})
    backend = _failing_auditor_probe(error)
    return _by_name(await run_doctor(path, backends_factory=lambda c: {"local": backend}))


async def test_a_timeout_on_the_auditor_probe_points_at_the_server_and_the_timeout(tmp_path):
    checks = await _auditor_checks(tmp_path, TransientBackendError("local: timed out"))
    audit = checks["model fake-model auditor schema"]
    assert audit.status is CheckStatus.FAIL
    assert audit.message == "json_schema request failed: local: timed out"
    assert audit.fix == "check the server logs; on a timeout raise backends.local.timeout_s"
    assert checks["model fake-model"].status is CheckStatus.PASS  # the gate line is unaffected


async def test_a_context_overflow_on_the_auditor_probe_points_at_the_context(tmp_path):
    checks = await _auditor_checks(tmp_path, ContextOverflowError("local: context too long"))
    audit = checks["model fake-model auditor schema"]
    assert audit.status is CheckStatus.FAIL
    assert audit.message == "json_schema request failed: local: context too long"
    assert audit.fix == (
        "the request exceeds the model's context: raise the server's context length, "
        "or set models.fake-model.context_window to the server's real length; json_schema "
        "sends the schema out of band, json_object and none spell it into the prompt"
    )
    assert len(audit.fix) < 260
    assert checks["model fake-model"].status is CheckStatus.PASS


async def test_a_rejection_on_a_json_object_model_does_not_tell_it_to_set_json_object(tmp_path):
    checks = await _auditor_checks(
        tmp_path, PermanentBackendError("local: HTTP 400: no"), structured_output="json_object"
    )
    audit = checks["model fake-model auditor schema"]
    assert audit.status is CheckStatus.FAIL
    assert audit.message == "json_object request failed: local: HTTP 400: no"
    assert audit.fix == "check the model id and server logs"


async def test_a_reply_cut_by_the_servers_default_limit_does_not_blame_a_cap(tmp_path):
    checks = await _auditor_checks(tmp_path, OutputTruncatedError("local: length"))
    audit = checks["model fake-model auditor schema"]
    assert audit.status is CheckStatus.FAIL
    assert audit.message == "the AuditByRule reply was cut by the server's default output limit"
    assert audit.fix == (
        "set models.fake-model.max_output_tokens above the server's default: an AuditByRule "
        "needs about 60 tokens per rule (17 here) plus any reasoning the model emits first"
    )


# ---------------------------------------------------------------- the repair turn (R-M15-5)


class RepairOnce(FakeBackend):
    """A model whose first structured reply is `first` and whose repaired reply is `repaired`
    (the synthetic answer by default); the test completion is answered as usual."""

    def __init__(self, first: str = '{"ok": true}', repaired: str | BaseException | None = None):
        super().__init__()
        self.first, self.repaired = first, repaired

    async def chat(self, request):
        if request.schema_name in ("Ping", "WindowEcho"):
            return await super().chat(request)
        self.requests.append(request)
        if not any(m.role == "assistant" for m in request.messages):
            return ChatResponse(content=self.first)
        if isinstance(self.repaired, BaseException):
            raise self.repaired
        if self.repaired is not None:
            return ChatResponse(content=self.repaired)
        payload = parse_input([m.model_dump() for m in request.messages])
        return ChatResponse(content=json.dumps(synthetic_response(payload)))


def _json_object_config(tmp_path):
    model = {"backend": "local", "context_window": 4096, "structured_output": "json_object"}
    return _config(tmp_path, "http://unused.test/v1", models={"fake-model": model})


async def test_a_model_that_needs_one_repair_turn_warns_and_doctor_still_passes(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    backend = RepairOnce()
    report = await run_doctor(
        _json_object_config(tmp_path), backends_factory=lambda cfg: {"local": backend}
    )
    checks = _by_name(report)
    check = checks["model fake-model"]
    assert check.status is CheckStatus.WARN and report.ok  # WARN never fails doctor
    assert check.message == (
        "test completion succeeded; json_object output works after one repair turn (GateVerdict); "
        "reasoning: absent under json_object"
    )
    assert check.fix == (
        "nothing to change for a run, which repairs the reply the same way; every structured "
        "call on models.fake-model may cost a second request"
    )
    audit = checks["model fake-model auditor schema"]
    assert audit.status is CheckStatus.WARN
    assert audit.message == "json_object output works after one repair turn (AuditByRule, 17 rules)"
    sent = [r.schema_name for r in backend.requests]
    assert sent == [
        "Ping",
        "GateVerdict",
        "GateVerdict",
        "AuditByRule",
        "AuditByRule",
        "WindowEcho",
    ]


async def test_the_probes_repair_turn_is_the_one_a_run_sends(tmp_path, monkeypatch):
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    path = _json_object_config(tmp_path)
    cfg, _ = load_config(path)
    run_backend = RepairOnce()
    runner = AgentRunner(cfg, {"local": run_backend}, PromptLibrary(), CallLog())
    await runner.run(
        role="gate",
        model_key="fake-model",
        prompt_id="gate",
        prompt_vars={"mode": "verify", "tone": ""},
        payload=PROBE_PAYLOAD,
        output_type=GateVerdict,
    )
    probe_backend = RepairOnce()
    await run_doctor(path, backends_factory=lambda c: {"local": probe_backend})
    run_first, run_repair = run_backend.requests
    probe_first, probe_repair = [
        r for r in probe_backend.requests if r.schema_name == "GateVerdict"
    ]
    # the run's prompt is the gate template, the probe's its own; the repair turn is the same
    assert run_repair.messages[2:] == probe_repair.messages[2:]
    assert probe_repair.messages[:2] == probe_first.messages
    assert probe_repair.messages[2] == ChatMessage(role="assistant", content='{"ok": true}')
    assert probe_repair.messages[3].content.startswith("Your previous response was rejected.")
    assert probe_repair.model_copy(update={"messages": []}) == probe_first.model_copy(
        update={"messages": []}
    )  # the same schema, mode and limits: only the turn differs


async def test_a_repaired_reply_that_is_still_wrong_fails_and_cites_its_own_error(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    backend = RepairOnce(repaired='{"supported": true}')
    report = await run_doctor(
        _json_object_config(tmp_path), backends_factory=lambda cfg: {"local": backend}
    )
    check = _by_name(report)["model fake-model"]
    assert check.status is CheckStatus.FAIL and not report.ok
    assert check.message.endswith(
        "the server did not return the requested JSON (json_object), even after one repair "
        "turn: not a GateVerdict: substance: Field required"  # the repaired reply's first error
    )
    assert check.fix == (
        "set models.fake-model.structured_output to none, or pick a model that follows a "
        "JSON schema"
    )


async def test_a_backend_error_on_the_repair_turn_fails_with_its_cause(tmp_path, monkeypatch):
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    backend = RepairOnce(repaired=TransientBackendError("local: timed out"))
    report = await run_doctor(
        _json_object_config(tmp_path), backends_factory=lambda cfg: {"local": backend}
    )
    check = _by_name(report)["model fake-model"]
    assert check.status is CheckStatus.FAIL
    assert check.message == (
        "test completion succeeded; json_object request failed on the repair turn: local: timed out"
    )
    assert check.fix == "check the server logs; on a timeout raise backends.local.timeout_s"
    assert [r.schema_name for r in backend.requests].count("GateVerdict") == 2  # no third try


def _json_schema_config(tmp_path):
    model = {"backend": "local", "context_window": 4096, "structured_output": "json_schema"}
    return _config(tmp_path, "http://unused.test/v1", models={"fake-model": model})


# json_schema is the mode where this matters: its first-turn fix for a rejected request is
# "set structured_output to json_object or none", which would blame a schema the server has
# just accepted. json_object's first-turn fix is already the generic one.
@pytest.mark.parametrize(
    ("config", "mode"),
    [(_json_schema_config, "json_schema"), (_json_object_config, "json_object")],
)
async def test_a_permanent_error_on_the_repair_turn_says_which_turn_and_does_not_blame_the_schema(
    tmp_path, monkeypatch, config, mode
):
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    backend = RepairOnce(repaired=PermanentBackendError("local: HTTP 400: bad history"))
    report = await run_doctor(config(tmp_path), backends_factory=lambda cfg: {"local": backend})
    check = _by_name(report)["model fake-model"]
    assert check.status is CheckStatus.FAIL
    assert check.message == (
        f"test completion succeeded; {mode} request failed on the repair turn: "
        "local: HTTP 400: bad history"
    )
    assert check.fix == "check the model id and server logs"


async def test_the_fake_server_can_play_a_model_that_needs_a_repair_turn(tmp_path, monkeypatch):
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    with FakeOpenAIServer(needs_repair=True) as srv:
        report = await run_doctor(_config(tmp_path, srv.base_url))
        checks = _by_name(report)
        assert report.ok
        assert checks["model fake-model"].message == (
            "test completion succeeded; json_schema output works after one repair turn "
            "(GateVerdict); reasoning: absent under json_schema"
        )
        assert checks["model fake-model auditor schema"].status is CheckStatus.WARN
        firsts = [r for r in srv.requests if len(r["messages"]) == 2]
        repairs = [r for r in srv.requests if len(r["messages"]) == 4]
        assert len(firsts) == 4 and len(repairs) == 2  # nor do the ping and the window probe


# M19: the hosted demo's storage (spec §12.1)


@pytest.fixture
def s3_env(monkeypatch, hermetic_aws):
    import boto3
    from moto import mock_aws

    monkeypatch.setenv("CORELATA_S3_ACCESS_KEY_ID", "test-key")
    monkeypatch.setenv("CORELATA_S3_SECRET_ACCESS_KEY", "test-secret")
    with mock_aws():
        boto3.client("s3", region_name="us-east-1").create_bucket(Bucket="corelata-files")
        yield


async def test_s3_storage_writable(tmp_path, server, s3_env):
    storage = {"kind": "s3", "bucket": "corelata-files", "prefix": "demo"}
    report = await run_doctor(_config(tmp_path, server.base_url, storage=storage), probe=False)
    check = _by_name(report)["storage"]
    assert check.status is CheckStatus.PASS
    assert check.message == "s3://corelata-files/demo is writable"


async def test_s3_storage_missing_bucket(tmp_path, server, s3_env):
    storage = {"kind": "s3", "bucket": "no-such-bucket", "endpoint_url": None}
    report = await run_doctor(_config(tmp_path, server.base_url, storage=storage), probe=False)
    check = _by_name(report)["storage"]
    assert check.status is CheckStatus.FAIL
    assert check.message.startswith("storage bucket no-such-bucket at AWS S3 is not writable")
    assert check.fix == "fix storage (bucket, endpoint_url, keys)"


async def test_the_proxy_secret_line_only_when_it_is_set(tmp_path, server, monkeypatch):
    plain = _by_name(await run_doctor(_config(tmp_path, server.base_url), probe=False))
    assert "auth" not in plain
    monkeypatch.setenv("CORELATA_PROXY_SECRET", "s" * 32)
    path = _config(tmp_path, server.base_url, auth={"proxy_secret_env": "CORELATA_PROXY_SECRET"})
    check = _by_name(await run_doctor(path, probe=False))["auth"]
    assert check.status is CheckStatus.PASS
    assert check.message == (
        "requests without the X-Corelata-Proxy-Secret header (CORELATA_PROXY_SECRET) are "
        "refused, /api/health excepted"
    )


async def test_the_worker_line_only_with_a_kick_url_which_is_never_called(tmp_path, server):
    plain = _by_name(await run_doctor(_config(tmp_path, server.base_url), probe=False))
    assert "worker" not in plain
    # an address nothing answers: the line passes without a request (a kick starts a worker)
    path = _config(tmp_path, server.base_url, worker={"kick_url": "https://kick.invalid/"})
    check = _by_name(await run_doctor(path))["worker"]
    assert check.status is CheckStatus.PASS
    assert check.message == "kicks https://kick.invalid/ when a job is queued"


async def test_local_storage_names_its_path(tmp_path, server):
    report = await run_doctor(_config(tmp_path, server.base_url), probe=False)
    check = _by_name(report)["storage"]
    assert check.message == f"{(tmp_path / 'files').resolve()} is writable"


async def test_s3_probe_left_behind_is_a_warning_naming_the_key(
    tmp_path, server, s3_env, monkeypatch
):
    from botocore.exceptions import ClientError

    from corelata.storage import S3Storage

    def refuse(**kw):
        raise ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "DeleteObject")

    storage = {"kind": "s3", "bucket": "corelata-files", "prefix": "demo"}
    real = S3Storage.check_writable

    def stuck(self):
        monkeypatch.setattr(self._s3, "delete_object", refuse)
        real(self)

    monkeypatch.setattr(S3Storage, "check_writable", stuck)
    report = await run_doctor(_config(tmp_path, server.base_url, storage=storage), probe=False)
    check = _by_name(report)["storage"]
    assert check.status is CheckStatus.WARN
    assert "demo/.corelata-check-" in check.message and " by hand" in check.fix


# ---------------------------------------------------------------- ingest.ocr (CRL-95)


def _tesseract(monkeypatch, *, installed=True, version="5.3.0", languages=("eng", "osd")):
    def langs():
        if isinstance(languages, Exception):
            raise languages
        return sorted(languages)

    monkeypatch.setattr(ocr, "tesseract_path", lambda: "/usr/bin/tesseract" if installed else None)
    monkeypatch.setattr(ocr, "tesseract_version", lambda: version)
    monkeypatch.setattr(ocr, "installed_languages", langs)


@pytest.mark.parametrize(
    ("ingest", "tesseract", "status", "message"),
    [
        ({}, {}, "pass", "ingest.ocr is off; tesseract 5.3.0 with languages eng"),
        ({}, {"installed": False}, "pass", "ingest.ocr is off; tesseract is not installed"),
        (
            {"ocr": "auto", "ocr_languages": ["eng"]},
            {},
            "pass",
            "ingest.ocr is auto (eng); tesseract 5.3.0 with languages eng",
        ),
        (
            {"ocr": "auto"},
            {"installed": False},
            "warn",
            "ingest.ocr is auto but tesseract is not installed: uploads with scanned PDF pages "
            "will be refused",
        ),
        (
            {"ocr": "auto", "ocr_languages": ["eng", "fra", "deu"]},
            {"languages": ("osd",)},
            "warn",
            "ingest.ocr is auto but tesseract 5.3.0 with languages none lacks eng, fra, deu: "
            "uploads with scanned PDF pages will be refused",
        ),
        (
            {"ocr": "auto"},
            {"languages": ocr.OcrError("tesseract failed: exit 1")},
            "warn",
            "tesseract is installed but does not run: tesseract failed: exit 1",
        ),
    ],
)
async def test_doctor_reports_ocr(
    tmp_path, server, monkeypatch, ingest, tesseract, status, message
):
    """AC5: an OCR line (binary found, languages), and a warning when ocr: auto has no binary."""
    _tesseract(monkeypatch, **tesseract)
    report = await run_doctor(_config(tmp_path, server.base_url, ingest=ingest), probe=False)
    check = _by_name(report)["ocr"]
    assert (check.status.value, check.message) == (status, message)
    assert (check.fix == "") is (status == "pass")
    if status == "warn":
        assert "operator guide, Scanned PDFs" in check.fix


async def test_the_ocr_check_runs_off_the_event_loop(tmp_path, server, monkeypatch):
    on_loop: list[bool] = []

    def where():
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            on_loop.append(False)
        else:
            on_loop.append(True)
        return None

    monkeypatch.setattr(ocr, "tesseract_path", where)
    await run_doctor(_config(tmp_path, server.base_url), probe=False)
    assert on_loop == [False]


@pytest.mark.parametrize("reasoning", ["reasoning", "reasoning_content", "think"])
@pytest.mark.parametrize("mode", ["json_schema", "json_object"])
async def test_the_model_line_says_whether_the_model_reasoned_under_its_mode(
    tmp_path, monkeypatch, reasoning, mode
):
    """CRL-140: a server may drop the reasoning under structured output; doctor reads the
    GateVerdict probe's first reply, which is a run's first request."""
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    with FakeOpenAIServer(reasoning=reasoning) as srv:
        model = {"backend": "local", "context_window": 4096, "structured_output": mode}
        report = await run_doctor(_config(tmp_path, srv.base_url, models={"fake-model": model}))
    check = _by_name(report)["model fake-model"]
    assert check.status is CheckStatus.PASS  # a <think> block costs no repair turn
    assert check.message == (
        f"test completion succeeded; {mode} output works (GateVerdict); "
        f"reasoning: present under {mode}"
    )


async def test_every_doctor_request_carries_the_models_request_extra(tmp_path, monkeypatch):
    """CRL-140: with thinking turned off the way a run sends it, the model reasons no more."""
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    off = {"chat_template_kwargs": {"enable_thinking": False}}
    with FakeOpenAIServer(reasoning="reasoning") as srv:
        model = {"backend": "local", "context_window": 4096, "request_extra": off}
        report = await run_doctor(_config(tmp_path, srv.base_url, models={"fake-model": model}))
        assert srv.requests and all(
            r["chat_template_kwargs"] == off["chat_template_kwargs"] for r in srv.requests
        )
    assert _by_name(report)["model fake-model"].message.endswith(
        "reasoning: absent under json_schema"
    )


async def test_a_none_model_whose_ping_is_cut_gets_no_reasoning_part(tmp_path):
    class Cut(FakeBackend):
        async def chat(self, request):
            if request.schema_name == "Ping":
                raise OutputTruncatedError("local: output truncated")
            return await super().chat(request)

    model = {"backend": "local", "context_window": 4096, "structured_output": "none"}
    path = _config(tmp_path, "http://unused.test/v1", models={"fake-model": model})
    report = await run_doctor(path, backends_factory=lambda cfg: {"local": Cut()})
    assert _by_name(report)["model fake-model"].message == "test completion succeeded"


async def test_an_auditor_that_is_the_writers_model_is_a_warning(tmp_path, server):
    # CRL-141: a model judging its own drafts is a known risk; the doctor says so, never fails
    report = await run_doctor(_config(tmp_path, server.base_url), probe=False)
    check = _by_name(report)["roles"]
    assert check.status is CheckStatus.WARN
    assert check.message == (
        "the writer and the auditor are the same model (fake-model): a model tends to favour "
        "its own drafts when it audits them"
    )
    assert "different model family" in check.fix
    assert report.ok


async def test_the_same_served_model_under_two_keys_is_the_same_model(tmp_path, server):
    models = {
        "drafting": {"backend": "local", "name": "shared-id", "context_window": 4096},
        "checking": {"backend": "local", "name": "shared-id", "context_window": 4096},
    }
    roles = {r: {"model": "drafting"} for r in ("gate", "writer", "conveyor")}
    path = _config(
        tmp_path, server.base_url, models=models, roles={**roles, "auditor": {"model": "checking"}}
    )
    check = _by_name(await run_doctor(path, probe=False))["roles"]
    assert check.status is CheckStatus.WARN
    assert "(drafting and checking both serve shared-id on local)" in check.message


async def test_a_different_auditor_passes(tmp_path, server):
    models = {
        "drafting": {"backend": "local", "context_window": 4096},
        "checking": {"backend": "local", "context_window": 4096},
    }
    roles = {r: {"model": "drafting"} for r in ("gate", "writer", "conveyor")}
    path = _config(
        tmp_path, server.base_url, models=models, roles={**roles, "auditor": {"model": "checking"}}
    )
    check = _by_name(await run_doctor(path, probe=False))["roles"]
    assert check.status is CheckStatus.PASS
    assert check.message == "the auditor (checking) is a different model from the writer (drafting)"


async def test_without_a_verifier_no_verifier_probe_is_sent(tmp_path, server, monkeypatch):
    """CRL-145: `roles.verifier` unset, doctor sends what it sent before."""
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    report = await run_doctor(_config(tmp_path, server.base_url))
    assert not [c for c in report.checks if "verifier" in c.name]
    assert [r["response_format"]["json_schema"]["name"] for r in server.requests[1:]] == [
        "GateVerdict",
        "AuditByRule",
        "WindowEcho",
    ]


async def test_the_verifier_probe_sends_the_schema_a_run_sends(tmp_path, server, monkeypatch):
    """CRL-145: with `roles.verifier` set, its model gets a `ClaimSupport` probe on its own line,
    the request a run's verifier call makes (`stages.verify.verifier_payload`)."""
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    roles = {r: {"model": "fake-model"} for r in ("gate", "writer", "conveyor", "auditor")}
    path = _config(tmp_path, server.base_url, roles={**roles, "verifier": {"model": "fake-model"}})
    report = await run_doctor(path)
    checks = _by_name(report)
    line = checks["model fake-model verifier schema"]
    assert line.status is CheckStatus.PASS
    assert line.message == "json_schema output works (ClaimSupport)"
    names = [c.name for c in report.checks]
    assert names.index("model fake-model verifier schema") == names.index("model fake-model") + 2
    verify = server.requests[-2]  # the window probe (CRL-211) comes after it
    assert verify["response_format"]["json_schema"]["name"] == "ClaimSupport"
    assert verify["response_format"]["json_schema"]["schema"] == strict_json_schema(
        ClaimSupport.model_json_schema()
    )
    payload = verify_probe_payload(False)
    assert [m["content"] for m in verify["messages"]] == [
        VERIFY_PROBE_SYSTEM,
        render_input(payload),
    ]
    assert payload == {
        "task": "verifier",
        "claim": {
            "id": "c1",
            "text": AUDIT_PROBE_DRAFT.claims[0].text,
            "kind": "fact",
            "likelihood_term": None,
        },
        "cited_units": [AUDIT_PROBE_UNITS[0]],
    }
    assert verify_probe_payload(True)["cited_units"] == [
        {**AUDIT_PROBE_UNITS[0], "quotes": [AUDIT_PROBE_QUOTES["c1"]["text"]]}
    ]


async def test_only_the_verifiers_model_gets_the_verifier_probe(tmp_path, monkeypatch):
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    path = _config(
        tmp_path,
        "http://127.0.0.1:9/v1",
        models={
            "a": {"backend": "local", "context_window": 4096},
            "b": {"backend": "local", "context_window": 4096},
        },
        roles={
            "gate": {"model": "a"},
            "writer": {"model": "a"},
            "conveyor": {"model": "a"},
            "auditor": {"model": "b"},
            "verifier": {"model": "a"},
        },
        pipeline={"evidence_quotes": "required"},
    )
    backend = FakeBackend(models=("a", "b"))
    report = await run_doctor(path, backends_factory=lambda cfg: {"local": backend})
    names = [c.name for c in report.checks if c.name.startswith("model ")]
    assert names == [
        "model a",
        "model a verifier schema",
        "model a context window",
        "model b",
        "model b auditor schema",
        "model b context window",
    ]
    assert [r.schema_name for r in backend.requests if r.model == "a"] == [
        "Ping",
        "GateVerdict",
        "ClaimSupport",
        "WindowEcho",
    ]
    sent = parse_input([m.model_dump() for m in backend.requests[2].messages])
    assert sent == verify_probe_payload(True)


async def test_a_reply_that_is_not_a_verdict_fails_the_verifier_probe(tmp_path, monkeypatch):
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    roles = {r: {"model": "fake-model"} for r in ("gate", "writer", "conveyor", "auditor")}
    path = _config(
        tmp_path, "http://127.0.0.1:9/v1", roles={**roles, "verifier": {"model": "fake-model"}}
    )
    backend = FakeBackend()
    backend.script("verifier", '{"verdict": "maybe"}', '{"verdict": "maybe", "reason": "x"}')
    report = await run_doctor(path, backends_factory=lambda cfg: {"local": backend})
    line = _by_name(report)["model fake-model verifier schema"]
    assert line.status is CheckStatus.FAIL
    assert "not a ClaimSupport" in line.message
    assert line.fix == "set models.fake-model.structured_output to json_object or none"


# ---------------------------------------------------------------- the challenger (CRL-280)


def _challenged(tmp_path, url, challenger="fake-model", **cfg):
    roles = {r: {"model": "fake-model"} for r in ("gate", "writer", "conveyor", "auditor")}
    return _config(tmp_path, url, roles={**roles, "challenger": {"model": challenger}}, **cfg)


async def test_without_a_challenger_doctor_says_and_sends_nothing_of_it(
    tmp_path, server, monkeypatch
):
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    report = await run_doctor(_config(tmp_path, server.base_url))
    assert not [c for c in report.checks if "challenger" in c.name]
    sent = [r["response_format"]["json_schema"]["name"] for r in server.requests[1:]]
    assert sent == ["GateVerdict", "AuditByRule", "WindowEcho"]


async def test_the_challenger_probe_sends_the_schema_a_run_sends(tmp_path, server, monkeypatch):
    """On its own line, the request a run's challenger call makes (`challenger_payload`)."""
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    report = await run_doctor(_challenged(tmp_path, server.base_url))
    line = _by_name(report)["model fake-model challenger schema"]
    assert line.status is CheckStatus.PASS
    assert line.message == "json_schema output works (CounterCase)"
    names = [c.name for c in report.checks]
    assert names.index(line.name) == names.index("model fake-model auditor schema") + 1
    sent = server.requests[-2]  # the window probe (CRL-211) comes after it
    assert sent["response_format"]["json_schema"]["name"] == "CounterCase"
    assert sent["response_format"]["json_schema"]["schema"] == strict_json_schema(
        counter_case_type(["probe/u1", "probe/u2"]).model_json_schema()
    )
    payload = challenger_payload(
        AUDIT_PROBE_DRAFT.key_judgments[0], AUDIT_PROBE_DRAFT.claims, AUDIT_PROBE_UNITS
    )
    assert [m["content"] for m in sent["messages"]] == [
        CHALLENGE_PROBE_SYSTEM,
        render_input(payload),
    ]


async def test_a_reply_that_is_not_a_counter_case_fails_the_challenger_probe(tmp_path, monkeypatch):
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    models = {k: {"backend": "local", "context_window": 4096} for k in ("fake-model", "other")}
    path = _challenged(tmp_path, "http://127.0.0.1:9/v1", "other", models=models)
    backend = FakeBackend(models=("fake-model", "other"))
    backend.script("challenger", '{"counter_case": 1}', '{"quotes": []}')
    report = await run_doctor(path, backends_factory=lambda cfg: {"local": backend})
    line = _by_name(report)["model other challenger schema"]  # its own model alone is asked
    assert line.status is CheckStatus.FAIL and "not a CounterCase" in line.message
    assert "model fake-model challenger schema" not in _by_name(report)


async def test_a_challenger_that_is_the_writers_model_is_a_warning(tmp_path, server):
    report = await run_doctor(_challenged(tmp_path, server.base_url), probe=False)
    check = _by_name(report)["challenger role"]
    assert check.status is CheckStatus.WARN
    assert check.message == (
        "the writer and the challenger are the same model (fake-model): a model tends to favour "
        "its own drafts when it argues against them"
    )
    assert "roles.challenger.model" in check.fix and report.ok
    assert _by_name(report)["roles"].message.startswith("the writer and the auditor are")


async def test_a_challenger_served_the_writers_model_under_another_key_is_a_warning(
    tmp_path, server
):
    models = {
        "fake-model": {"backend": "local", "context_window": 4096},
        "again": {"backend": "local", "name": "fake-model", "context_window": 4096},
        "other": {"backend": "local", "context_window": 4096},
    }
    path = _challenged(tmp_path, server.base_url, "again", models=models)
    check = _by_name(await run_doctor(path, probe=False))["challenger role"]
    assert check.status is CheckStatus.WARN
    assert "(fake-model and again both serve fake-model on local)" in check.message
    path = _challenged(tmp_path, server.base_url, "other", models=models)
    check = _by_name(await run_doctor(path, probe=False))["challenger role"]
    assert check.status is CheckStatus.PASS
    assert check.message == (
        "the challenger (other) is a different model from the writer (fake-model)"
    )


# ---------------------------------------------------------------- the context window (CRL-211)


def _window_config(tmp_path, url, window=8192, **model):
    cfg = {"backend": "local", "context_window": window, **model}
    return _config(tmp_path, url, models={"fake-model": cfg})


def _task(body) -> str:
    return parse_input(body["messages"])["task"]


def _window_requests(server):
    return [r for r in server.requests if _task(r) == "window"]


def _words(payload) -> int:
    return len(payload["filler_a"].split()) + len(payload["filler_b"].split())


WINDOW_FIXES = (
    "OLLAMA_CONTEXT_LENGTH",
    "PARAMETER num_ctx",
    "llama.cpp -c",
    "vLLM --max-model-len",
    "lower models.fake-model.context_window",
)


async def test_a_server_that_cuts_the_prompt_silently_fails_the_window_line(tmp_path, monkeypatch):
    """CRL-211 criterion 1: Ollama past its window keeps the prompt's tail and says nothing; the
    markers at the start of an 8192-token prompt never reach a model with 4096."""
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    with FakeOpenAIServer(truncate_at=4096) as srv:
        report = await run_doctor(_window_config(tmp_path, srv.base_url))
        [sent] = _window_requests(srv)
    check = _by_name(report)["model fake-model context window"]
    assert check.status is CheckStatus.FAIL and not report.ok
    payload = parse_input(sent["messages"])
    words = _words(payload)
    assert check.message == (
        f"'fake-model' did not see the start marker of a prompt of {words} words, under the "
        "configured 8192 tokens; the server counted 4096 prompt tokens: it cut the prompt to a "
        "smaller window"
    )
    for fix in WINDOW_FIXES:
        assert fix in check.fix, fix
    names = [c.name for c in report.checks]
    assert names.index("model fake-model context window") == names.index("model fake-model") + 2


async def test_a_healthy_server_passes_with_a_prompt_near_the_configured_window(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    with FakeOpenAIServer() as srv:
        report = await run_doctor(_window_config(tmp_path, srv.base_url))
        [sent] = _window_requests(srv)
    assert report.ok
    check = _by_name(report)["model fake-model context window"]
    payload = parse_input(sent["messages"])
    assert list(payload) == ["task", "start", "filler_a", "middle", "filler_b", "end"]
    words = _words(payload)
    counted = sum(len(m["content"].split()) for m in sent["messages"])  # the fake counts words
    assert check.status is CheckStatus.PASS
    assert check.message == (
        f"configured 8192: all three markers came back from a prompt of {words} words; the "
        f"server counted {counted} prompt tokens"
    )
    assert sent["max_tokens"] == 1024  # the reply's room, never the model's cap
    assert words > 0.7 * 8192 and words + 1024 < 8192 and counted >= 0.95 * words
    assert sent["response_format"]["json_schema"]["name"] == "WindowEcho"


async def test_the_reply_room_follows_a_smaller_cap(tmp_path, monkeypatch):
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    with FakeOpenAIServer() as srv:
        await run_doctor(_window_config(tmp_path, srv.base_url, max_output_tokens=512))
        [sent] = _window_requests(srv)
    assert sent["max_tokens"] == 512


class CountsMaxTokens(FakeBackend):
    """A server that counts the request's max_tokens against its window, as llama-cpp-python, TGI
    and LiteLLM do: the prompt's words plus max_tokens over 32768 overflow."""

    window = 32768

    async def chat(self, request):
        words = sum(len(m.content.split()) for m in request.messages)
        if words + (request.max_tokens or 0) > self.window:
            raise ContextOverflowError("local: HTTP 400: maximum context length is 32768")
        return await super().chat(request)


async def test_a_large_output_cap_does_not_overflow_a_server_that_counts_it(tmp_path):
    """Plan check 2 #1: 32768 configured, max_output_tokens 8192; the probe's own max_tokens keeps
    prompt and reply inside the window."""
    backend = CountsMaxTokens()
    path = _window_config(tmp_path, "http://unused.test/v1", 32768, max_output_tokens=8192)
    report = await run_doctor(path, backends_factory=lambda cfg: {"local": backend})
    check = _by_name(report)["model fake-model context window"]
    assert check.status is CheckStatus.PASS, check
    [window] = [r for r in backend.requests if r.schema_name == "WindowEcho"]
    assert window.max_tokens == 1024


async def test_a_reported_window_at_least_the_configured_one_is_not_probed(tmp_path, monkeypatch):
    """Criterion 2: vLLM and SGLang list `max_model_len`; such a server errors past it."""
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    with FakeOpenAIServer(reported_window=8192) as srv:
        report = await run_doctor(_window_config(tmp_path, srv.base_url, 4096))
        assert _window_requests(srv) == []
    check = _by_name(report)["model fake-model context window"]
    assert check.status is CheckStatus.PASS
    assert check.message == "configured 4096, server reports 8192; not probed"
    assert report.ok


@pytest.mark.parametrize("probe", [True, False])
async def test_a_reported_window_smaller_than_the_configured_one_warns(
    tmp_path, monkeypatch, probe
):
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    with FakeOpenAIServer(reported_window=2048) as srv:
        report = await run_doctor(_window_config(tmp_path, srv.base_url, 4096), probe=probe)
        assert _window_requests(srv) == []
    check = _by_name(report)["model fake-model context window"]
    assert check.status is CheckStatus.WARN and report.ok
    assert check.message == (
        "configured 4096, server reports 2048; not probed: the server refuses or cuts a prompt "
        "over 2048 tokens"
    )
    assert check.fix == (
        "lower models.fake-model.context_window to 2048, or raise the server's context length "
        "(vLLM --max-model-len)"
    )


async def test_without_probing_or_a_reported_window_there_is_no_window_line(tmp_path, server):
    report = await run_doctor(_window_config(tmp_path, server.base_url), probe=False)
    assert "model fake-model context window" not in _by_name(report)
    assert server.requests == []


def _window_stub(content: str | BaseException, tokens: int | Callable[[int], int] | None = None):
    """`tokens`: the prompt count the server reports, or a function of the filler words sent."""

    class Stub(FakeBackend):
        async def chat(self, request):
            if request.schema_name != "WindowEcho":
                return await super().chat(request)
            self.requests.append(request)
            if isinstance(content, BaseException):
                raise content
            payload = parse_input([m.model_dump() for m in request.messages])
            text = content.format(**payload)
            counted = tokens(_words(payload)) if callable(tokens) else tokens
            return ChatResponse(content=text, tokens_in=counted)

    return Stub()


async def _window_line(tmp_path, backend, **model):
    path = _window_config(tmp_path, "http://unused.test/v1", **model)
    report = await run_doctor(path, backends_factory=lambda cfg: {"local": backend})
    return report, _by_name(report)["model fake-model context window"]


async def test_a_full_count_without_the_markers_is_an_ambiguous_warning(tmp_path, monkeypatch):
    """Plan check 2 #4 and 3 #4: the server counted about the whole prompt, so it may have read
    it and the model not answered; doctor cannot tell, and does not fail."""
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    backend = _window_stub('{{"start": "", "middle": "", "end": ""}}', tokens=7000)
    report, check = await _window_line(tmp_path, backend)
    assert check.status is CheckStatus.WARN and report.ok
    words = _words(parse_input([m.model_dump() for m in backend.requests[-1].messages]))
    assert check.message == (
        f"the reply lacks the start, middle and end markers of a prompt of {words} words, though "
        "the server counted 7000 prompt tokens, about all of it: the model may have ignored the "
        "instruction, or the server may have cut the prompt after counting it"
    )
    assert "OLLAMA_CONTEXT_LENGTH" in check.fix and "follows instructions" in check.fix


async def test_a_count_just_under_the_prompt_is_still_a_failure(tmp_path):
    """Plan check 3 #4: an unread prompt costs at least its words, so 0.9 of them is a cut."""
    backend = _window_stub('{{"start": "", "middle": "{middle}", "end": "{end}"}}', tokens=None)
    _, probe = await _window_line(tmp_path, backend)
    words = _words(parse_input([m.model_dump() for m in backend.requests[-1].messages]))
    backend = _window_stub(
        '{{"start": "", "middle": "{middle}", "end": "{end}"}}', tokens=int(0.9 * words)
    )
    _, check = await _window_line(tmp_path, backend)
    assert probe.status is check.status is CheckStatus.FAIL
    assert probe.message.endswith(
        "the server reported no token count: it likely cut the prompt to a smaller window"
    )


async def test_a_missing_middle_with_a_low_count_fails_naming_the_middle(tmp_path):
    """OpenRouter's middle-out transform drops the middle of a prompt too long for its endpoint."""
    backend = _window_stub('{{"start": "{start}", "middle": "", "end": "{end}"}}', tokens=1200)
    report, check = await _window_line(tmp_path, backend)
    assert check.status is CheckStatus.FAIL and not report.ok
    assert check.message.startswith("'fake-model' did not see the middle marker of a prompt of ")
    assert "start" not in check.message


@pytest.mark.parametrize(
    ("error", "status", "message", "fix"),
    [
        (
            ContextOverflowError("local: HTTP 400: maximum context length is 4096"),
            CheckStatus.FAIL,
            "overflowed the server's context: local: HTTP 400: maximum context length is 4096",
            "OLLAMA_CONTEXT_LENGTH",
        ),
        (  # newer llama.cpp words its overflow this way, from a backend that does not classify it
            PermanentBackendError(
                "local: HTTP 400: the request exceeds the available context size, try increasing it"
            ),
            CheckStatus.FAIL,
            "overflowed the server's context: local: HTTP 400: the request exceeds the available "
            "context size, try increasing it",
            "llama.cpp -c",
        ),
        (  # CRL-240: and inside a stream, or with a 5xx: worth a retry to a run, still a refusal
            TransientBackendError(
                "local: error in the streamed reply: the request exceeds the available context "
                "size, try increasing it"
            ),
            CheckStatus.FAIL,
            "overflowed the server's context: local: error in the streamed reply: the request "
            "exceeds the available context size",
            "llama.cpp -c",
        ),
        (  # CRL-240: a server that refuses the probe's max_tokens is not a proxy's body limit
            PermanentBackendError(
                "local: HTTP 400: Unsupported parameter: 'max_tokens' is not supported with this "
                "model. Use 'max_completion_tokens' instead."
            ),
            CheckStatus.WARN,
            "window not checked: local: HTTP 400: Unsupported parameter: 'max_tokens'",
            "max_completion_tokens",
        ),
        (
            PermanentBackendError(
                "local: HTTP 400: max_tokens is too large: 1024. This model supports at most 512 "
                "completion tokens, whereas you provided 1024."
            ),
            CheckStatus.WARN,
            "window not checked: local: HTTP 400: max_tokens is too large",
            "set models.fake-model.max_output_tokens to the model's output limit",
        ),
        (
            TransientBackendError("local: timeout calling chat/completions"),
            CheckStatus.WARN,
            "window not checked: local: timeout calling chat/completions",
            "raise backends.local.timeout_s",
        ),
        (  # plan check 3 #3: a proxy's body limit, TGI's wording: unknown, so not a failure
            PermanentBackendError("local: HTTP 413: Request Entity Too Large"),
            CheckStatus.WARN,
            "window not checked: local: HTTP 413: Request Entity Too Large",
            "body size",
        ),
        (
            OutputTruncatedError("local: output truncated (finish_reason=length)"),
            CheckStatus.WARN,
            "window not checked: the reply was cut at max_tokens=1024",
            "reasons",
        ),
    ],
)
async def test_a_failed_window_probe_says_whether_the_window_was_checked(
    tmp_path, error, status, message, fix
):
    _, check = await _window_line(tmp_path, _window_stub(error))
    assert check.status is status
    assert message in check.message
    assert fix in check.fix
    if "max_tokens" in str(error):  # CRL-240: the refusal names the reply's room, not a proxy
        assert "body size" not in check.fix


def _window_sse(*chunks: dict) -> bytes:
    return "".join(f"data: {json.dumps(c)}\n\n" for c in chunks).encode() + b"data: [DONE]\n\n"


async def test_a_streamed_overflow_fails_the_window_line(tmp_path):
    """CRL-240: with `stream: true`, llama.cpp answers 200 and sends its overflow inside the
    stream; the line fails as for a refused whole request, not "window not checked"."""
    overflow = {
        "error": {
            "code": 400,
            "message": "the request exceeds the available context size, try increasing it",
            "type": "exceed_context_size_error",
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "fake-model"}]})
        body = json.loads(request.content)
        assert body["stream"] is True
        payload = parse_input(body["messages"])
        if payload["task"] == "window":
            return httpx.Response(200, content=_window_sse(overflow), headers=SSE)
        content = json.dumps(synthetic_response(payload))
        delta = {"index": 0, "delta": {"content": content}, "finish_reason": "stop"}
        return httpx.Response(200, content=_window_sse({"choices": [delta]}), headers=SSE)

    backend = OpenAICompatBackend(
        "local", "http://unused.test/v1", transport=httpx.MockTransport(handler), stream=True
    )
    path = _window_config(tmp_path, "http://unused.test/v1")
    report = await run_doctor(path, backends_factory=lambda cfg: {"local": backend})
    check = _by_name(report)["model fake-model context window"]
    assert check.status is CheckStatus.FAIL and not report.ok
    assert "overflowed the server's context" in check.message
    assert "available context size" in check.message
    assert "llama.cpp -c" in check.fix


SSE = {"content-type": "text/event-stream"}


class Reasons(FakeBackend):
    """CRL-240: a reasoning model (Qwen3, gpt-oss, DeepSeek-R1 on Ollama) whose every reply
    carries its thinking, and which spends `thinks` output tokens thinking before it copies the
    window probe's markers: a smaller max_tokens cuts the reply. `truncate_at` (FakeBackend) cuts
    the probe's prompt silently, as Ollama past its window does."""

    def __init__(self, thinks: int = 2000, **kw) -> None:
        super().__init__(**kw)
        self.thinks = thinks

    async def chat(self, request):
        if request.schema_name == "WindowEcho" and (request.max_tokens or 0) < self.thinks:
            self.requests.append(request)
            raise OutputTruncatedError("local: output truncated (finish_reason=length)")
        reply = await super().chat(request)
        return reply.model_copy(update={"reasoning": "weighing the input"})


def _window_request(backend) -> ChatRequest:
    [request] = [r for r in backend.requests if r.schema_name == "WindowEcho"]
    return request


async def test_a_reasoning_model_on_a_cutting_server_fails_the_window_line(tmp_path):
    """CRL-240 case 2: a model doctor saw reason gets more reply room, so its thinking no longer
    hides a server that cuts the prompt behind a "reply was cut" warning and exit 0."""
    backend = Reasons(truncate_at=4096)
    path = _window_config(tmp_path, "http://unused.test/v1", 16384)
    report = await run_doctor(path, backends_factory=lambda cfg: {"local": backend})
    assert _by_name(report)["model fake-model"].message.endswith(
        "reasoning: present under json_schema"
    )
    check = _by_name(report)["model fake-model context window"]
    assert check.status is CheckStatus.FAIL and not report.ok, check
    assert "did not see the start and middle markers" in check.message
    request = _window_request(backend)
    assert request.max_tokens == 4096


async def test_a_reasoning_model_on_a_healthy_server_passes_inside_the_window(tmp_path):
    """No healthy server fails: the larger room comes off the prompt, so a server that counts
    max_tokens against its window still holds both."""
    backend = Reasons()
    path = _window_config(tmp_path, "http://unused.test/v1", 16384)
    report = await run_doctor(path, backends_factory=lambda cfg: {"local": backend})
    check = _by_name(report)["model fake-model context window"]
    assert check.status is CheckStatus.PASS, check
    request = _window_request(backend)
    words = _words(parse_input([m.model_dump() for m in request.messages]))
    assert words + request.max_tokens < 16384 and words > 0.6 * 16384


@pytest.mark.parametrize(
    ("window", "cap", "room"),
    [
        (4096, None, 1024),  # a quarter of a small window is under the usual room: the usual
        (8192, None, 2048),  # a quarter of the window, so the prompt still fills most of it
        (32768, None, 4096),
        (32768, 3000, 3000),  # the model's own cap, as for any model
    ],
)
async def test_a_reasoning_models_reply_room(tmp_path, window, cap, room):
    backend = Reasons(thinks=0)
    path = _window_config(tmp_path, "http://unused.test/v1", window, max_output_tokens=cap)
    report = await run_doctor(path, backends_factory=lambda cfg: {"local": backend})
    assert _by_name(report)["model fake-model context window"].status is CheckStatus.PASS
    assert _window_request(backend).max_tokens == room


async def test_a_none_model_whose_test_completion_is_cut_gets_the_reasoning_room(tmp_path):
    """A `none` model's reasoning part comes from its test completion, which a reasoning model's
    thinking cuts at 50 tokens: that cut is the sign it reasons."""

    class CutPing(FakeBackend):
        async def chat(self, request):
            if request.schema_name == "Ping":
                raise OutputTruncatedError("local: output truncated")
            return await super().chat(request)

    backend = CutPing()
    path = _window_config(tmp_path, "http://unused.test/v1", 16384, structured_output="none")
    await run_doctor(path, backends_factory=lambda cfg: {"local": backend})
    assert _window_request(backend).max_tokens == 4096


async def test_reasoning_dropped_under_structured_output_still_gets_the_reasoning_room(tmp_path):
    """A server may drop the reasoning under json_schema while the model still thinks (CRL-140):
    the test completion's reasoning is the sign then."""

    class Dropped(FakeBackend):
        async def chat(self, request):
            reply = await super().chat(request)
            if request.schema_name == "Ping":
                return reply.model_copy(update={"reasoning": "weighing the input"})
            return reply

    backend = Dropped()
    path = _window_config(tmp_path, "http://unused.test/v1", 16384)
    report = await run_doctor(path, backends_factory=lambda cfg: {"local": backend})
    assert _by_name(report)["model fake-model"].message.endswith(
        "reasoning: absent under json_schema"
    )
    assert _window_request(backend).max_tokens == 4096


@pytest.mark.parametrize(("cap", "raise_it"), [(None, False), (2048, True)])
async def test_a_reasoning_model_cut_even_so_says_what_helps(tmp_path, cap, raise_it):
    backend = Reasons(thinks=100000)
    path = _window_config(tmp_path, "http://unused.test/v1", 16384, max_output_tokens=cap)
    report = await run_doctor(path, backends_factory=lambda cfg: {"local": backend})
    check = _by_name(report)["model fake-model context window"]
    assert check.status is CheckStatus.WARN and report.ok
    room = cap or 4096
    assert check.message == f"window not checked: the reply was cut at max_tokens={room}"
    assert ("raise models.fake-model.max_output_tokens" in check.fix) is raise_it
    if not raise_it:
        assert "the probe allows a model that reasons 4096" in check.fix
        assert "request_extra" in check.fix


# a window whose probe sends a multiple of 20 filler words (6200), so 0.95 of them is whole
WHOLE_SHARE_WINDOW = 8219


@pytest.mark.parametrize(("share", "status"), [(0, CheckStatus.WARN), (-1, CheckStatus.FAIL)])
async def test_a_count_at_exactly_the_read_share_is_the_ambiguous_warning(tmp_path, share, status):
    """CRL-240 case 4: a count of exactly 0.95 of the words sent is "about all of it" (a warning);
    one token fewer is a cut (a failure). The window makes the words a multiple of 20, so 0.95
    of them is a whole count."""
    stub = _window_stub(
        '{{"start": "", "middle": "{middle}", "end": "{end}"}}',
        tokens=lambda words: 19 * words // 20 + share,
    )
    _, check = await _window_line(tmp_path, stub, window=WHOLE_SHARE_WINDOW)
    words = _words(parse_input([m.model_dump() for m in stub.requests[-1].messages]))
    assert words % 20 == 0, words
    assert check.status is status, check


@pytest.mark.parametrize(("cap", "raise_it"), [(512, True), (4096, False)])
async def test_a_cut_window_reply_says_to_raise_the_cap_only_when_that_helps(
    tmp_path, cap, raise_it
):
    """The probe's room is the model's cap, at most 1024: raising a cap at or past 1024 does not
    give the probe's reply more room, so the fix does not ask for it."""
    error = OutputTruncatedError("local: output truncated (finish_reason=length)")
    _, check = await _window_line(tmp_path, _window_stub(error), max_output_tokens=cap)
    assert check.status is CheckStatus.WARN
    assert check.message == f"window not checked: the reply was cut at max_tokens={min(cap, 1024)}"
    assert ("raise models.fake-model.max_output_tokens" in check.fix) is raise_it
    if not raise_it:
        assert "the probe allows 1024 whatever max_output_tokens says" in check.fix


async def test_the_markers_are_fresh_each_run(tmp_path, monkeypatch):
    """Plan check 3 #5: a server that caches an identical prompt reports a low count for it."""
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    with FakeOpenAIServer() as srv:
        path = _window_config(tmp_path, srv.base_url)
        await run_doctor(path)
        await run_doctor(path)
        first, second = (parse_input(r["messages"]) for r in _window_requests(srv))
    for name in ("start", "middle", "end"):
        assert first[name] != second[name]
    assert len({first["start"], first["middle"], first["end"]}) == 3


async def test_one_served_model_and_window_is_probed_once(tmp_path, monkeypatch):
    """Plan check 3 #8: two keys that send the same id with the same window share one probe."""
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    models = {
        "drafting": {"backend": "local", "name": "shared-id", "context_window": 8192},
        "checking": {"backend": "local", "name": "shared-id", "context_window": 8192},
    }
    roles = {r: {"model": "drafting"} for r in ("gate", "writer", "conveyor")}
    path = _config(
        tmp_path,
        "http://unused.test/v1",
        models=models,
        roles={**roles, "auditor": {"model": "checking"}},
    )
    backend = FakeBackend(models=("shared-id",))
    report = await run_doctor(path, backends_factory=lambda cfg: {"local": backend})
    checks = _by_name(report)
    assert checks["model drafting context window"].status is CheckStatus.PASS
    assert checks["model checking context window"].status is CheckStatus.PASS
    assert [r.schema_name for r in backend.requests].count("WindowEcho") == 1


async def test_keys_with_different_reply_rooms_are_probed_apart(tmp_path, monkeypatch):
    """The same id and window under two caps sends two probes, each with its own max_tokens, so
    each key's line reports what was sent for it."""
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    models = {
        "drafting": {"backend": "local", "name": "shared-id", "context_window": 8192},
        "checking": {
            "backend": "local",
            "name": "shared-id",
            "context_window": 8192,
            "max_output_tokens": 512,
        },
    }
    roles = {r: {"model": "drafting"} for r in ("gate", "writer", "conveyor")}
    path = _config(
        tmp_path,
        "http://unused.test/v1",
        models=models,
        roles={**roles, "auditor": {"model": "checking"}},
    )
    backend = FakeBackend(models=("shared-id",))
    await run_doctor(path, backends_factory=lambda cfg: {"local": backend})
    windows = [r.max_tokens for r in backend.requests if r.schema_name == "WindowEcho"]
    assert sorted(windows) == [512, 1024]


async def test_a_ranker_model_gets_no_window_line(tmp_path, monkeypatch):
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    models = {
        "fake-model": {"backend": "local", "context_window": 4096},
        "rank": {"backend": "local", "context_window": 4096, "kind": "rerank"},
    }
    path = _config(
        tmp_path,
        "http://unused.test/v1",
        models=models,
        roles={**{r: {"model": "fake-model"} for r in ROLES}, "ranker": {"model": "rank"}},
    )
    backend = FakeBackend(models=("fake-model", "rank"), reported_windows={"rank": 2048})
    report = await run_doctor(path, backends_factory=lambda cfg: {"local": backend})
    assert "model rank context window" not in _by_name(report)
    assert "model fake-model context window" in _by_name(report)


async def test_a_reported_window_is_found_under_latest(tmp_path):
    path = _config(
        tmp_path,
        "http://unused.test/v1",
        models={"m": {"backend": "local", "name": "phi4-mini", "context_window": 4096}},
        roles={r: {"model": "m"} for r in ROLES},
    )
    served = FakeBackend(models=("phi4-mini:latest",), reported_windows={"phi4-mini:latest": 4096})
    report = await run_doctor(path, probe=False, backends_factory=lambda cfg: {"local": served})
    check = _by_name(report)["model m context window"]
    assert check.message == "configured 4096, server reports 4096; not probed"


async def test_a_backend_without_reported_windows_or_with_a_bad_one_is_probed(tmp_path):
    """A plugin backend kind keeps no `reported_windows`; a value that is not a whole number is
    no window either. Both get the marker probe."""
    plugin = FakeBackend()
    del plugin.reported_windows
    flag = FakeBackend(reported_windows={"fake-model": True})
    for backend in (plugin, flag):
        _, check = await _window_line(tmp_path, backend)
        assert check.status is CheckStatus.PASS
        assert check.message.startswith("configured 8192: all three markers came back")
        assert [r.schema_name for r in backend.requests].count("WindowEcho") == 1


async def test_all_markers_back_without_a_count_passes(tmp_path):
    backend = _window_stub('{{"start": "{start}", "middle": "{middle}", "end": "{end}"}}')
    _, check = await _window_line(tmp_path, backend)
    words = _words(parse_input([m.model_dump() for m in backend.requests[-1].messages]))
    assert check.status is CheckStatus.PASS
    assert check.message == (
        f"configured 8192: all three markers came back from a prompt of {words} words"
    )


async def test_a_window_probe_that_crashes_fails_only_its_line(tmp_path, monkeypatch):
    async def boom(*_a, **_k):
        raise RuntimeError("kaput")

    monkeypatch.setattr("corelata.doctor._window_probe", boom)
    report, check = await _window_line(tmp_path, FakeBackend())
    assert check.status is CheckStatus.FAIL
    assert check.message == "internal error: RuntimeError: kaput"
    assert _by_name(report)["model fake-model"].status is CheckStatus.PASS


# --- CRL-276: certificates from the site's own CA ----------------------------------------------


@pytest.fixture
def https_server(tmp_path, monkeypatch):
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    with https_stub(tmp_path) as stub:
        yield stub


async def test_an_untrusted_backend_certificate_says_what_to_set(tmp_path, https_server):
    report = await run_doctor(_config(tmp_path, f"{https_server.url}/v1"), probe=False)
    check = _by_name(report)["backend local"]
    assert check.status is CheckStatus.FAIL
    assert check.message == (
        "certificate not trusted: set tls.ca_file or backends.local.ca_file "
        f"({https_server.url}/v1)"
    )
    assert "set tls.ca_file or backends.local.ca_file to it" in check.fix
    path = _config(tmp_path, f"{https_server.url}/v1", tls={"ca_file": str(https_server.ca_file)})
    report = await run_doctor(path, probe=False)
    check = _by_name(report)["backend local"]
    assert check.status is CheckStatus.PASS and "stub-model" not in check.message


async def test_an_untrusted_backend_certificate_leaves_base_url_credentials_out(
    tmp_path, https_server
):
    url = https_server.url.replace("https://", "https://ana:s3cret@") + "/v1"
    check = _by_name(await run_doctor(_config(tmp_path, url), probe=False))["backend local"]
    assert check.status is CheckStatus.FAIL
    assert check.message.endswith(f"({https_server.url}/v1)")
    assert "s3cret" not in check.message and "ana" not in check.message


async def test_a_backend_certificate_for_another_host_names_the_url_setting(tmp_path, https_server):
    path = _config(
        tmp_path, f"{https_server.ip_url}/v1", tls={"ca_file": str(https_server.ca_file)}
    )
    check = _by_name(await run_doctor(path, probe=False))["backend local"]
    assert check.status is CheckStatus.FAIL and "does not match the host" in check.message
    assert check.fix == "set backends.local.base_url to a host name the server's certificate names"


async def test_an_untrusted_coglossa_certificate_says_what_to_set(tmp_path, server, https_server):
    coglossa = {"coglossa": {"base_url": https_server.url}}
    path = _config(tmp_path, server.base_url, integrations=coglossa)
    check = _by_name(await run_doctor(path, probe=True))["coglossa"]
    assert check.status is CheckStatus.FAIL
    assert check.message == f"certificate not trusted: set tls.ca_file ({https_server.url})"
    path = _config(
        tmp_path,
        server.base_url,
        integrations=coglossa,
        tls={"ca_file": str(https_server.ca_file)},
    )
    assert _by_name(await run_doctor(path, probe=True))["coglossa"].status is CheckStatus.PASS
    path = _config(
        tmp_path,
        server.base_url,
        integrations={"coglossa": {"base_url": https_server.ip_url}},
        tls={"ca_file": str(https_server.ca_file)},
    )
    check = _by_name(await run_doctor(path, probe=True))["coglossa"]
    assert check.status is CheckStatus.FAIL and "does not match the host" in check.message
    assert "integrations.coglossa.base_url" in check.fix


async def test_an_unreadable_ca_file_fails_the_config_check_by_name(tmp_path, monkeypatch):
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    path = _config(tmp_path, "http://127.0.0.1:9/v1", tls={"ca_file": "site-ca.pem"})
    report = await run_doctor(path, probe=False)
    [check] = report.checks
    assert check.name == "config" and check.status is CheckStatus.FAIL
    assert "tls.ca_file: cannot read" in check.message
    assert str(tmp_path.resolve() / "site-ca.pem") in check.message


# CRL-291: the access audit's sink, its path and whether it can be written


def _no_container(monkeypatch, tmp_path, *, inside: bool = False):
    """Point the container markers at tmp_path; `inside` creates one of them."""
    import corelata.doctor as doctor

    markers = (tmp_path / "markers" / ".dockerenv", tmp_path / "markers" / ".containerenv")
    if inside:
        markers[1].parent.mkdir(parents=True, exist_ok=True)
        markers[1].touch()
    monkeypatch.setattr(doctor, "CONTAINER_MARKERS", markers)


async def _audit_line(tmp_path, server, monkeypatch, *, inside=False, **audit):
    _no_container(monkeypatch, tmp_path, inside=inside)
    path = _config(tmp_path, server.base_url, **({"audit": audit} if audit else {}))
    report = await run_doctor(path, probe=False)
    return report, _by_name(report)["audit"]


async def test_audit_file_sink_writable_and_not_yet_created(tmp_path, server, monkeypatch):
    report, check = await _audit_line(tmp_path, server, monkeypatch, sink="file")
    target = tmp_path / "files" / "audit" / "events.jsonl"
    assert check.status is CheckStatus.PASS
    assert check.message == f"sink file at {target}: writable; the first event creates it"
    assert not target.exists() and not target.parent.exists()  # the check creates nothing
    assert report.ok


async def test_audit_file_sink_existing_file_is_writable(tmp_path, server, monkeypatch):
    target = tmp_path / "audit.jsonl"
    target.write_text('{"x": 1}\n', encoding="utf-8")
    _, check = await _audit_line(tmp_path, server, monkeypatch, sink="file", path=str(target))
    assert check.status is CheckStatus.PASS
    assert check.message == f"sink file at {target}: writable"
    assert target.read_text(encoding="utf-8") == '{"x": 1}\n'  # left as it was


async def test_audit_file_sink_existing_file_not_writable(tmp_path, server, monkeypatch):
    target = tmp_path / "audit.jsonl"
    target.write_text("", encoding="utf-8")
    real_access = os.access
    monkeypatch.setattr(
        "corelata.doctor.os.access",
        lambda p, mode: False if Path(p) == target else real_access(p, mode),
    )
    report, check = await _audit_line(tmp_path, server, monkeypatch, sink="file", path=str(target))
    assert check.status is CheckStatus.FAIL
    assert check.message == f"sink file at {target}: not writable by this user"
    assert "audit.path" in check.fix and "10001" in check.fix
    assert not report.ok


async def test_audit_file_sink_at_a_device_passes_and_at_a_directory_fails(
    tmp_path, server, monkeypatch
):
    """The API appends to whatever is not a directory (O_APPEND), a device included."""
    _, check = await _audit_line(tmp_path, server, monkeypatch, sink="file", path="/dev/null")
    assert check.status is CheckStatus.PASS
    assert check.message == "sink file at /dev/null: writable"

    target = tmp_path / "a-directory"
    target.mkdir()
    report, check = await _audit_line(tmp_path, server, monkeypatch, sink="file", path=str(target))
    assert check.status is CheckStatus.FAIL
    assert check.message == f"sink file at {target}: a directory, not a file"
    assert not report.ok


async def test_audit_file_sink_not_writable(tmp_path, server, monkeypatch):
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    target = blocker / "audit" / "events.jsonl"
    report, check = await _audit_line(tmp_path, server, monkeypatch, sink="file", path=str(target))
    assert check.status is CheckStatus.FAIL
    assert check.message == (
        f"sink file at {target}: not writable: {blocker} is not a directory this user can write"
    )
    assert not report.ok


async def test_audit_stderr_inside_a_container_warns(tmp_path, server, monkeypatch):
    report, check = await _audit_line(tmp_path, server, monkeypatch, inside=True)
    assert check.status is CheckStatus.WARN
    assert check.message.startswith("sink stderr inside a container: ")
    assert "stderr is kept only as long as the container's log" in check.message
    assert "Docker" not in check.message and "Podman" not in check.message  # engine-neutral
    assert "set audit: { sink: file }" in check.fix
    assert report.ok  # a warning: smoke tests and the air-gap doctor steps still pass


async def test_audit_stderr_outside_a_container_passes(tmp_path, server, monkeypatch):
    _, check = await _audit_line(tmp_path, server, monkeypatch)
    assert check.status is CheckStatus.PASS
    assert check.message == "sink stderr: each event goes to the API's standard error"


@pytest.mark.parametrize("inside", [False, True])
async def test_audit_events_off(tmp_path, server, monkeypatch, inside):
    _, check = await _audit_line(tmp_path, server, monkeypatch, inside=inside, events=False)
    assert check.status is CheckStatus.PASS
    assert check.message == "audit.events is false: the access audit is off"


@pytest.mark.parametrize("probe", [True, False])
async def test_the_audit_check_runs_off_the_event_loop(tmp_path, server, monkeypatch, probe):
    import corelata.doctor as doctor

    on_loop: list[bool] = []
    real = doctor._audit_sink

    def watched(cfg):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            on_loop.append(False)
        else:
            on_loop.append(True)
        return real(cfg)

    monkeypatch.setattr(doctor, "_audit_sink", watched)
    _no_container(monkeypatch, tmp_path)
    report = await run_doctor(_config(tmp_path, server.base_url), probe=probe)
    assert on_loop == [False]
    names = [c.name for c in report.checks]
    assert names.index("audit") == names.index("storage") + 1


def test_audit_file_sink_without_a_path(make_config):
    """validate_config refuses it (S3 storage, no audit.path); the check says so anyway."""
    from corelata.doctor import _audit_sink

    cfg = make_config(storage={"kind": "s3", "bucket": "corelata-test"}, audit={"sink": "file"})
    check = _audit_sink(cfg)
    assert check.status is CheckStatus.FAIL
    assert check.message == "sink file has no path: S3 storage has no files volume"
    assert check.fix == "set audit.path"


# ---------------------------------------------------------------- FIPS mode (CRL-281)


@pytest.mark.parametrize(
    ("host", "openssl", "status", "message"),
    [
        (None, True, "pass", "this host does not report a FIPS mode"),
        ("0\n", False, "pass", "the host is not in FIPS mode"),
        ("1\n", True, "pass", "the host is in FIPS mode and Python's OpenSSL follows it"),
        ("1\n", False, "warn", "the host is in FIPS mode, but Python's OpenSSL does not follow it"),
        (
            "1\n",
            None,
            "warn",
            "the host is in FIPS mode, but this Python cannot say whether its OpenSSL follows it",
        ),
    ],
)
async def test_doctor_reports_fips_mode(
    tmp_path, server, monkeypatch, host, openssl, status, message
):
    """AC2: the host's mode, and whether this process's OpenSSL follows it."""
    import corelata.doctor as doctor

    switch = tmp_path / "fips_enabled"
    if host is not None:
        switch.write_text(host)
    monkeypatch.setattr(doctor, "FIPS_ENABLED", switch)
    monkeypatch.setattr(doctor, "_openssl_fips", lambda: openssl)
    report = await run_doctor(_config(tmp_path, server.base_url), probe=False)
    check = _by_name(report)["fips"]
    assert (check.status.value, check.message) == (status, message)
    assert (check.fix == "") is (status == "pass")


def test_a_fips_switch_that_cannot_be_read_is_not_reported(tmp_path, monkeypatch):
    import corelata.doctor as doctor

    monkeypatch.setattr(doctor, "FIPS_ENABLED", tmp_path)  # a directory: an OSError on reading
    assert doctor._fips().message == "this host does not report a FIPS mode"


def test_openssl_fips_asks_the_openssl_python_uses(monkeypatch):
    import _hashlib

    import corelata.doctor as doctor

    for mode in (0, 1):
        monkeypatch.setattr(_hashlib, "get_fips_mode", lambda mode=mode: mode)
        assert doctor._openssl_fips() is bool(mode)
    monkeypatch.setitem(sys.modules, "_hashlib", None)  # a Python built without OpenSSL
    assert doctor._openssl_fips() is None
