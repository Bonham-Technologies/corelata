from pathlib import Path

import pytest
import trustme
import yaml
from pydantic import ValidationError

from corelata.config import (
    CONFIG_ENV,
    ConfigError,
    CorelataConfig,
    EvidenceQuotes,
    StructuredOutput,
    config_hash,
    default_config_path,
    load_config,
    validate_config,
)
from corelata.ingest.base import MAX_UNITS
from corelata.ingest.ocr import OcrSettings
from tests.conftest import BASE_CONFIG


def _write(tmp_path: Path, data: dict) -> Path:
    path = tmp_path / "corelata.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def test_defaults(make_config):
    cfg = make_config()
    assert cfg.models["model-a"].structured_output is StructuredOutput.JSON_SCHEMA
    assert cfg.retry.max_attempts == 3
    assert cfg.standards.default_pack == "icd203-base"
    assert cfg.standards.default_profile is None
    assert cfg.pipeline.max_iterations == 2
    assert cfg.pipeline.digest_threshold_tokens == 6000
    assert cfg.pipeline.gate_unit_budget_tokens == 12000
    assert cfg.audit.store_llm_io is True
    assert cfg.roles.profiler is None
    assert cfg.integrations.coglossa is None
    assert cfg.database.url_env == "CORELATA_DATABASE_URL"


def test_all_roles_lists_configured_roles(make_config):
    cfg = make_config(roles={**BASE_CONFIG["roles"], "profiler": {"model": "model-b"}})
    assert cfg.roles.all_roles() == [
        ("gate", "model-a"),
        ("writer", "model-a"),
        ("conveyor", "model-b"),
        ("auditor", "model-b"),
        ("profiler", "model-b"),
    ]


def test_the_structurer_falls_back_to_the_writers_model_and_leaves_the_hash(make_config):
    """CRL-94: `roles.structurer` is optional; unset it is the writer's model and is left out of
    the dump, so `config_hash` is the one a configuration without it had."""
    from corelata.config import config_hash

    plain = make_config()
    assert plain.roles.model_for("structurer") == "model-a"
    assert "structurer" not in plain.model_dump()["roles"]
    own = make_config(roles={**BASE_CONFIG["roles"], "structurer": {"model": "model-b"}})
    assert own.roles.model_for("structurer") == "model-b"
    assert own.roles.all_roles()[-1] == ("structurer", "model-b")
    assert config_hash(own) != config_hash(plain)


def test_render_cache_mb_defaults_to_64_and_may_be_zero():
    from corelata.config import ApiConfig

    assert ApiConfig().render_cache_mb == 64
    assert ApiConfig(render_cache_mb=0).render_cache_mb == 0  # 0 turns the cache off
    with pytest.raises(ValidationError):
        ApiConfig(render_cache_mb=-1)


def test_parse_slots_default_to_the_cpus_and_the_wait_to_30_s(make_config):
    """CRL-295: operational, so neither is part of config_hash."""
    from corelata.config import ApiConfig, config_hash

    assert (ApiConfig().parse_slots, ApiConfig().parse_wait_s) == (None, 30.0)
    for wrong in ({"parse_slots": 0}, {"parse_wait_s": 0}, {"parse_wait_s": 3601}):
        with pytest.raises(ValidationError):
            ApiConfig.model_validate(wrong)
    own = make_config(api={"parse_slots": 1, "parse_wait_s": 5})
    assert config_hash(own) == config_hash(make_config())


def test_job_retention_days_defaults_to_30_and_must_be_positive():
    from corelata.config import WorkerConfig

    assert WorkerConfig().job_retention_days == 30
    with pytest.raises(ValidationError):
        WorkerConfig(job_retention_days=0)


def test_discovery_deadline_defaults_to_ten_minutes_and_is_at_least_one():
    from corelata.config import WorkerConfig

    assert WorkerConfig().discovery_deadline_s == 600
    assert WorkerConfig(discovery_deadline_s=60).discovery_deadline_s == 60
    with pytest.raises(ValidationError, match="greater than or equal to 60"):
        WorkerConfig(discovery_deadline_s=59.9)


def test_discovery_start_deadline_defaults_to_an_hour_and_is_at_least_one_minute():
    from corelata.config import WorkerConfig

    assert WorkerConfig().discovery_start_deadline_s == 3600
    assert WorkerConfig(discovery_start_deadline_s=60).discovery_start_deadline_s == 60
    with pytest.raises(ValidationError, match="greater than or equal to 60"):
        WorkerConfig(discovery_start_deadline_s=59.9)


def test_valid_config_has_no_issues(make_config):
    assert validate_config(make_config()) == []


def test_unknown_backend_and_model_are_errors(make_config):
    cfg = make_config(models={"model-a": {"backend": "nope", "context_window": 8192}})
    messages = [i.message for i in validate_config(cfg) if i.level == "error"]
    assert any("unknown backend 'nope'" in m for m in messages)
    assert any("role 'conveyor' references unknown model 'model-b'" in m for m in messages)


def test_missing_api_key_env_is_error(make_config, monkeypatch):
    monkeypatch.delenv("CORELATA_TEST_KEY", raising=False)
    cfg = make_config(
        backends={"fake": {"base_url": "http://x/v1", "api_key_env": "CORELATA_TEST_KEY"}}
    )
    messages = [i.message for i in validate_config(cfg)]
    assert any("CORELATA_TEST_KEY is not set" in m for m in messages)


def test_missing_packs_dir_is_error(make_config, tmp_path):
    cfg = make_config(standards={"packs_dir": str(tmp_path / "nope")})
    messages = [i.message for i in validate_config(cfg)]
    assert any("packs_dir" in m and "not found" in m for m in messages)


def test_unknown_key_is_rejected(tmp_path):
    with pytest.raises(ConfigError, match="chunking"):
        load_config(_write(tmp_path, {**BASE_CONFIG, "chunking": {}}))


def test_load_resolves_relative_paths(tmp_path):
    (tmp_path / "packs").mkdir()
    (tmp_path / "prompts").mkdir()
    data = {**BASE_CONFIG, "standards": {"packs_dir": "packs"}, "prompts_dir": "prompts"}
    cfg, issues = load_config(_write(tmp_path, data))
    assert cfg.standards.packs_dir == (tmp_path / "packs").resolve()
    assert cfg.prompts_dir == (tmp_path / "prompts").resolve()
    assert cfg.storage.path.is_absolute()
    assert issues == []


def test_load_errors_are_one_line(tmp_path):
    path = _write(tmp_path, {**BASE_CONFIG, "models": {}})
    with pytest.raises(ConfigError) as e:
        load_config(path)
    message = str(e.value)
    assert "\n" not in message and "unknown model" in message and "more problem" in message


def test_load_missing_file(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "nope.yaml")


def test_load_invalid_yaml(tmp_path):
    path = tmp_path / "corelata.yaml"
    path.write_text("backends: [", encoding="utf-8")
    with pytest.raises(ConfigError, match="invalid YAML"):
        load_config(path)


def test_load_non_mapping(tmp_path):
    path = tmp_path / "corelata.yaml"
    path.write_text("- a\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="mapping"):
        load_config(path)


def test_how_long_a_run_waits_for_a_server_leaves_the_config_hash(make_config):
    """CRL-314: the wait shapes no output, and a configuration without it keeps its hash."""
    retry = BASE_CONFIG["retry"]
    waits = make_config(retry={**retry, "outage_wait_s": 900})
    assert config_hash(waits) == config_hash(make_config())
    assert config_hash(make_config(retry={**retry, "max_attempts": 9})) != config_hash(waits)


def test_config_hash_ignores_operational_sections(make_config):
    a = make_config()
    b = make_config(
        api={"web_dir": None},
        worker={"concurrency": 7},
        auth={"mode": "none", "logout_url": "/oauth2/sign_out"},  # M18: operational too
    )
    c = make_config(pipeline={"max_iterations": 3})
    assert config_hash(a) == config_hash(b)
    assert config_hash(a) != config_hash(c)
    assert len(config_hash(a)) == 16


def test_null_section_means_defaults(make_config):
    cfg = make_config(database=None, storage=None, worker=None, api=None, auth=None)
    assert cfg.worker.concurrency == 2


def test_default_config_path(monkeypatch):
    monkeypatch.delenv(CONFIG_ENV, raising=False)
    assert default_config_path() == Path("corelata.yaml")
    monkeypatch.setenv(CONFIG_ENV, "/etc/corelata.yaml")
    assert default_config_path() == Path("/etc/corelata.yaml")


BASE_URL_REFUSED = (
    "backends.fake.base_url: Value error, must not contain a query string (?...) or a fragment "
    "(#...): Corelata adds the request path (/chat/completions, /models) to base_url, so it "
    "would land inside the query. Write the server's address and path only, such as "
    "http://models:8000/v1, and give a key with api_key_env (the name of an environment "
    "variable that holds it)"
)


@pytest.mark.parametrize(
    "base_url",
    [
        "http://h/v1?key=abc",
        "http://h/v1?",
        "http://h/v1#models",
        "http://h:8000/v1/?api-version=1",
    ],
)
def test_a_base_url_with_a_query_or_a_fragment_is_refused(tmp_path, base_url):
    path = _write(tmp_path, {**BASE_CONFIG, "backends": {"fake": {"base_url": base_url}}})
    with pytest.raises(ConfigError) as refused:
        load_config(path)
    assert str(refused.value) == f"{path}: {BASE_URL_REFUSED}"


@pytest.mark.parametrize("base_url", ["http://h/v1", "http://h:8000/v1/", "https://u:p@h/v1"])
def test_a_plain_base_url_is_accepted(make_config, base_url):
    assert make_config(backends={"fake": {"base_url": base_url}}).backends["fake"].base_url == (
        base_url
    )


def test_auth_header_must_be_http_token(make_config):
    with pytest.raises(ValueError, match="HTTP header name"):
        make_config(auth={"mode": "trusted_header", "header": "bad header"})


def test_example_config_loads():
    cfg, issues = load_config(Path(__file__).parents[1] / "corelata.example.yaml")
    assert cfg.standards.default_pack == "icd203-base" and issues == []
    assert cfg.worker.discovery_start_deadline_s == 3600  # both limits are written out
    assert cfg.worker.discovery_deadline_s == 600


def test_evidence_quotes_default_off_and_required_for_a_new_install():
    """CRL-93: an install upgraded without the key keeps its behaviour; the example config a
    new install starts from asks for quotes. Both settings shape output: config_hash names them."""
    pipeline = CorelataConfig.model_validate(BASE_CONFIG).pipeline
    assert pipeline.evidence_quotes is EvidenceQuotes.OFF and pipeline.quote_match_threshold == 1.0
    # the engine's example, the bundle's (deploy/install.sh copies it) and the demo stack's
    # (CRL-120: the demo runs the synthetic model, which quotes)
    root = Path(__file__).parents[2]
    for example in (
        root / "engine" / "corelata.example.yaml",
        root / "deploy" / "config" / "corelata.example.yaml",
        root / "deploy" / "config" / "corelata.demo.yaml",
    ):
        raw = yaml.safe_load(example.read_text(encoding="utf-8"))["pipeline"]
        assert raw["evidence_quotes"] == "required", example
        assert raw["quote_match_threshold"] == 1.0, example
    hashes = {
        config_hash(CorelataConfig.model_validate({**BASE_CONFIG, "pipeline": pipeline}))
        for pipeline in (
            {},
            {"evidence_quotes": "required"},
            {"evidence_quotes": "optional"},
            {"quote_match_threshold": 0.9},
        )
    }
    assert len(hashes) == 4
    for bad in ({"evidence_quotes": "always"}, {"quote_match_threshold": 0.4}):
        with pytest.raises(ValidationError):
            CorelataConfig.model_validate({**BASE_CONFIG, "pipeline": bad})


def test_pipeline_digest_chunk_tokens_default_and_floor():
    assert CorelataConfig.model_validate(BASE_CONFIG).pipeline.digest_chunk_tokens == 4000
    with pytest.raises(ValidationError):
        CorelataConfig.model_validate({**BASE_CONFIG, "pipeline": {"digest_chunk_tokens": 10}})


def test_pipeline_writer_unit_budget_default_and_floor():
    assert CorelataConfig.model_validate(BASE_CONFIG).pipeline.writer_unit_budget_tokens == 16000
    with pytest.raises(ValidationError):
        CorelataConfig.model_validate(
            {**BASE_CONFIG, "pipeline": {"writer_unit_budget_tokens": 10}}
        )


@pytest.mark.parametrize("url", ["/logout", "https://idp.example/logout?x=1", "http://p/out"])
def test_logout_url_accepts_a_site_path_or_an_http_url(make_config, url):
    assert make_config(auth={"logout_url": url}).auth.logout_url == url


@pytest.mark.parametrize("url", ["javascript:alert(1)", "//evil.example", "data:text/html,x", ""])
def test_logout_url_refuses_anything_else(make_config, url):
    with pytest.raises(ValueError, match="site path starting with /"):
        make_config(auth={"logout_url": url})


def test_logout_url_defaults_to_none(make_config):
    assert make_config().auth.logout_url is None


@pytest.mark.parametrize(
    "url",
    [
        "/\\evil.example",  # a backslash is a slash to a browser
        "/\t/evil.example",  # the URL parser strips the tab: //evil.example
        "/\n/evil.example",
        "https://ok.example/ x",
        "/a\\b",
        "https://ok.example/\x00",
    ],
)
def test_logout_url_refuses_what_a_browser_reads_as_another_site(make_config, url):
    with pytest.raises(ValueError, match="site path starting with /"):
        make_config(auth={"logout_url": url})


# M19: storage.kind s3 (copied from Coglossa, spec §12.1)

S3_KEYS = ("CORELATA_S3_ACCESS_KEY_ID", "CORELATA_S3_SECRET_ACCESS_KEY")


def test_storage_kind_defaults_to_local_and_s3_is_accepted(make_config):
    assert make_config().storage.kind == "local"
    assert make_config(storage={"path": "/x"}).storage.kind == "local"
    cfg = make_config(storage={"kind": "s3", "bucket": "bkt", "endpoint_url": "https://e/s3"})
    assert (cfg.storage.kind, cfg.storage.bucket, cfg.storage.endpoint_url) == (
        "s3",
        "bkt",
        "https://e/s3",
    )
    assert cfg.storage.region == "us-east-1" and cfg.storage.prefix == ""
    assert (cfg.storage.access_key_id_env, cfg.storage.secret_access_key_env) == S3_KEYS


def test_s3_storage_rejects_unknown_fields_and_kinds(make_config):
    with pytest.raises(ValidationError):
        make_config(storage={"kind": "s3", "bucket": "bkt", "path": "/x"})
    with pytest.raises(ValidationError):
        make_config(storage={"kind": "s3"})  # a bucket is required
    with pytest.raises(ValidationError):
        make_config(storage={"kind": "gcs"})


@pytest.mark.parametrize("missing", S3_KEYS)
def test_s3_storage_keys_must_be_set(tmp_path, monkeypatch, missing):
    for var in S3_KEYS:
        monkeypatch.setenv(var, "set")
    monkeypatch.setenv(missing, "")
    path = _write(tmp_path, {**BASE_CONFIG, "storage": {"kind": "s3", "bucket": "bkt"}})
    with pytest.raises(ConfigError, match=f"storage: environment variable {missing} is not set"):
        load_config(path)


def test_s3_storage_is_not_path_resolved_and_leaves_the_config_hash(tmp_path, monkeypatch):
    for var in S3_KEYS:
        monkeypatch.setenv(var, "set")
    local, _ = load_config(_write(tmp_path, BASE_CONFIG))
    s3, issues = load_config(
        _write(tmp_path, {**BASE_CONFIG, "storage": {"kind": "s3", "bucket": "bkt"}})
    )
    assert s3.storage.kind == "s3" and s3.storage.bucket == "bkt" and issues == []
    assert config_hash(s3) == config_hash(local)  # storage is operational


# M19: auth.proxy_secret_env (copied from Coglossa, spec §12.1)


def test_proxy_secret_is_off_by_default(make_config):
    assert make_config().auth.proxy_secret_env is None


def test_proxy_secret_env_must_be_set(tmp_path, monkeypatch):
    monkeypatch.delenv("CORELATA_PROXY_SECRET", raising=False)
    path = _write(tmp_path, {**BASE_CONFIG, "auth": {"proxy_secret_env": "CORELATA_PROXY_SECRET"}})
    with pytest.raises(ConfigError, match="auth: environment variable CORELATA_PROXY_SECRET"):
        load_config(path)
    monkeypatch.setenv("CORELATA_PROXY_SECRET", "")  # empty is as good as unset
    with pytest.raises(ConfigError, match="CORELATA_PROXY_SECRET is not set"):
        load_config(path)
    monkeypatch.setenv("CORELATA_PROXY_SECRET", "s" * 32)
    cfg, _ = load_config(path)
    assert cfg.auth.proxy_secret_env == "CORELATA_PROXY_SECRET"
    assert config_hash(cfg) == config_hash(load_config(_write(tmp_path, BASE_CONFIG))[0])


def test_an_empty_proxy_secret_name_is_refused_not_read_as_off(tmp_path):
    for name in ("", "  "):
        path = _write(tmp_path, {**BASE_CONFIG, "auth": {"proxy_secret_env": name}})
        with pytest.raises(ConfigError, match="auth.proxy_secret_env: .*must name an environment"):
            load_config(path)


# M19: worker.kick_url, kick_token_env, extra_headers_env (copied from Coglossa, spec §12.1)


def test_the_kick_is_off_by_default_and_its_url_must_be_http(make_config):
    worker = make_config().worker
    assert (worker.kick_url, worker.kick_token_env, worker.extra_headers_env) == (None, None, {})
    assert make_config(worker={"kick_url": "https://k/x"}).worker.kick_url == "https://k/x"
    with pytest.raises(ValidationError, match="must be an http:// or https:// URL"):
        make_config(worker={"kick_url": "ftp://k/x"})


def test_extra_header_names_must_be_http_tokens(make_config):
    with pytest.raises(ValidationError, match="'Modal Key' is not an HTTP header name"):
        make_config(worker={"extra_headers_env": {"Modal Key": "K"}})


def test_the_kick_variables_must_be_set(tmp_path, monkeypatch):
    monkeypatch.setenv("KICK_TOKEN", "t")
    monkeypatch.setenv("PLATFORM_KEY", "k")
    monkeypatch.delenv("PLATFORM_SECRET", raising=False)
    worker = {
        "kick_url": "https://k/",
        "kick_token_env": "KICK_TOKEN",
        "extra_headers_env": {"Modal-Key": "PLATFORM_KEY", "Modal-Secret": "PLATFORM_SECRET"},
    }
    path = _write(tmp_path, {**BASE_CONFIG, "worker": worker})
    with pytest.raises(ConfigError, match="worker: environment variable PLATFORM_SECRET") as e:
        load_config(path)
    assert "PLATFORM_KEY" not in str(e.value) and "KICK_TOKEN" not in str(e.value)
    monkeypatch.delenv("KICK_TOKEN")
    with pytest.raises(ConfigError, match="KICK_TOKEN is not set .and 1 more problem"):
        load_config(path)
    monkeypatch.setenv("KICK_TOKEN", "t")
    monkeypatch.setenv("PLATFORM_SECRET", "s")
    cfg, _ = load_config(path)
    assert cfg.worker.extra_headers_env == worker["extra_headers_env"]
    assert config_hash(cfg) == config_hash(load_config(_write(tmp_path, BASE_CONFIG))[0])


def test_an_empty_kick_token_name_is_refused_not_read_as_off(make_config):
    for name in ("", "  "):
        with pytest.raises(ValidationError, match="must name an environment variable"):
            make_config(worker={"kick_url": "https://k/", "kick_token_env": name})


def test_the_kick_url_may_not_carry_a_credential(make_config):
    for url in ("https://user:pass@k/x", "http://token@k/"):
        with pytest.raises(ValidationError, match="must not contain a user name or password"):
            make_config(worker={"kick_url": url})
    assert make_config(worker={"kick_url": "https://k/x?a=b@c"}).worker.kick_url


def _with_coglossa(base_url: str) -> dict:
    return {**BASE_CONFIG, "integrations": {"coglossa": {"base_url": base_url}}}


@pytest.mark.parametrize(
    ("base_url", "reason"),
    [
        ("coglossa-api:8080", "must be an http:// or https:// URL"),
        ("ftp://coglossa/", "must be an http:// or https:// URL"),
        ("http:///api", "must be an http:// or https:// URL"),
        ("http://coglossa:8080?x=1", "must not contain a query string"),
        ("http://coglossa:8080/#frag", "must not contain a query string"),
        ("http://coglossa:8080/api", "must be Coglossa's root URL"),
        ("http://coglossa:8080/api/health", "must be Coglossa's root URL"),
        ("http://coglossa:8080/api/runs/r1/exports/json", "must be Coglossa's root URL"),
        ("http://[bad]", "is not a valid URL"),
        ("http://coglossa:abc", "is not a valid URL"),
    ],
)
def test_a_wrong_coglossa_base_url_is_refused_with_its_field_path(tmp_path, base_url, reason):
    """CRL-55: the Coglossa URL is checked as a backend's is, and named by its field path."""
    path = _write(tmp_path, _with_coglossa(base_url))
    with pytest.raises(ConfigError) as refused:
        load_config(path)
    message = str(refused.value)
    assert message.startswith(f"{path}: integrations.coglossa.base_url: Value error, {reason}")
    assert "http://coglossa-api:8080" in message  # the accepted shape, as an example


@pytest.mark.parametrize(
    "base_url",
    [
        "http://coglossa-api:8080",
        "http://coglossa:8080/",
        "https://u:p@h/coglossa",
        "http://h/apis",
    ],
)
def test_a_root_coglossa_base_url_is_accepted(tmp_path, base_url):
    cfg, _ = load_config(_write(tmp_path, _with_coglossa(base_url)))
    assert cfg.integrations.coglossa.base_url == base_url


@pytest.mark.parametrize(
    ("base_url", "reason"),
    [
        ("models:8000/v1", "must be an http:// or https:// URL"),
        ("http://h:8000/v1/chat/completions", "must not end in a request path"),
        ("http://h:8000/v1/models/", "must not end in a request path"),
        ("http://[::1", "is not a valid URL"),
    ],
)
def test_a_backend_base_url_without_a_scheme_or_ending_in_a_request_path_is_refused(
    tmp_path, base_url, reason
):
    path = _write(tmp_path, {**BASE_CONFIG, "backends": {"fake": {"base_url": base_url}}})
    with pytest.raises(ConfigError, match=f"backends.fake.base_url: Value error, {reason}"):
        load_config(path)


def test_a_plugin_backend_keeps_its_own_scheme_but_not_a_query(tmp_path, make_config):
    """A corelata.backends plugin kind owns its URL's scheme and path; the query rule holds."""
    plugin = {"kind": "grpc", "base_url": "grpc://x/chat/completions"}
    assert make_config(backends={"fake": plugin}).backends["fake"].base_url == plugin["base_url"]
    path = _write(
        tmp_path,
        {**BASE_CONFIG, "backends": {"fake": {"kind": "grpc", "base_url": "grpc://x?k=1"}}},
    )
    with pytest.raises(ConfigError, match="backends.fake.base_url: Value error, must not contain"):
        load_config(path)


def test_ingest_ocr_is_off_by_default_and_auto_gives_its_languages(make_config):
    """CRL-95: OCR is opt-in; auto reads scanned pages in the configured languages."""
    cfg = make_config()
    assert cfg.ingest.ocr == "off" and cfg.ingest.ocr_languages == ["eng"]
    assert cfg.ingest.ocr_settings() is None
    auto = make_config(ingest={"ocr": "auto", "ocr_languages": ["eng", "chi_sim"]})
    assert auto.ingest.ocr_settings() == OcrSettings(languages=("eng", "chi_sim"))
    assert make_config(ingest=None).ingest.ocr == "off"


def test_ingest_max_units_per_source_defaults_to_the_measured_cap(make_config):
    """CRL-177: a source holds at most this many units; the cap is positive."""
    assert make_config().ingest.max_units_per_source == MAX_UNITS == 50_000
    assert make_config(ingest={"max_units_per_source": 10}).ingest.max_units_per_source == 10
    with pytest.raises(ValidationError, match="max_units_per_source"):
        make_config(ingest={"max_units_per_source": 0})


def test_ingest_ocr_off_written_bare_in_yaml_reads_as_off(tmp_path):
    path = tmp_path / "corelata.yaml"
    path.write_text(yaml.safe_dump(BASE_CONFIG) + "ingest:\n  ocr: off\n", encoding="utf-8")
    cfg, _ = load_config(path)
    assert cfg.ingest.ocr == "off"
    path.write_text(yaml.safe_dump(BASE_CONFIG) + "ingest:\n  ocr: on\n", encoding="utf-8")
    with pytest.raises(ConfigError, match=r"ingest\.ocr: Input should be 'off' or 'auto'"):
        load_config(path)


@pytest.mark.parametrize("languages", [[], ["eng+fra"], ["../x"], ["e ng"]])
def test_ingest_ocr_languages_are_tesseract_codes(make_config, languages):
    with pytest.raises(ValidationError, match="ocr_languages"):
        make_config(ingest={"ocr": "auto", "ocr_languages": languages})


def test_ingest_leaves_the_config_hash(make_config):
    """What OCR read is recorded on each source; the run's settings hash does not change."""
    assert config_hash(make_config()) == config_hash(make_config(ingest={"ocr": "auto"}))


def test_deploy_configs_load_with_their_ocr_settings():
    deploy = Path(__file__).parents[2] / "deploy" / "config"
    example, demo = (
        CorelataConfig.model_validate(yaml.safe_load((deploy / name).read_text(encoding="utf-8")))
        for name in ("corelata.example.yaml", "corelata.demo.yaml")
    )
    assert example.ingest.ocr == "off" and demo.ingest.ocr == "auto"


def test_prior_judgments_default_and_bounds():
    """CRL-97: unset, project memory is off (`max_reports: 0`), so an upgraded install keeps its
    behaviour; the engine's example config (`engine/corelata.example.yaml`), read here, turns it
    on with three reports in 2000 tokens, while the bundle's (`deploy/config/`), which a new
    install starts from, leaves it unset. The settings shape output, so they are in
    config_hash."""
    from corelata.config import config_hash
    from tests.conftest import build_config

    cfg = build_config()
    assert cfg.pipeline.prior_judgments.max_reports == 0
    assert cfg.pipeline.prior_judgments.budget_tokens == 2000
    on = build_config(pipeline={"prior_judgments": {"max_reports": 3}})
    assert on.pipeline.prior_judgments.max_reports == 3
    assert config_hash(on) != config_hash(cfg)
    example_path = Path(__file__).parents[1] / "corelata.example.yaml"
    example = yaml.safe_load(example_path.read_text(encoding="utf-8"))["pipeline"]
    assert example["prior_judgments"] == {"max_reports": 3, "budget_tokens": 2000}
    for bad in ({"max_reports": -1}, {"max_reports": 21}, {"budget_tokens": 99}, {"x": 1}):
        with pytest.raises(ValidationError):
            build_config(pipeline={"prior_judgments": bad})


# CRL-214: auth.groups_header, groups_delimiter and admin_groups (project groups)

GROUPS = {"mode": "trusted_header", "groups_header": "X-Forwarded-Groups"}


def test_project_groups_are_off_by_default_and_leave_the_dump_and_the_hash(make_config):
    """Unset, the three settings leave the dump a run's `config_snapshot` stores, so it keeps
    the keys and the hash it had before them (golden values from before CRL-214)."""
    cfg = make_config()
    assert cfg.auth.groups_header is None
    assert cfg.auth.groups_delimiter == ","
    assert cfg.auth.admin_groups == []
    assert cfg.model_dump(mode="json")["auth"] == {
        "mode": "none",
        "header": "X-Remote-User",
        "logout_url": None,
        "proxy_secret_env": None,
    }
    assert config_hash(cfg) == "b3eb47f1434ecf39"
    on = make_config(auth={**GROUPS, "groups_delimiter": ";", "admin_groups": ["ops"]})
    assert on.model_dump(mode="json")["auth"] == {
        "mode": "trusted_header",
        "header": "X-Remote-User",
        "logout_url": None,
        "proxy_secret_env": None,
        "groups_header": "X-Forwarded-Groups",
        "groups_delimiter": ";",
        "admin_groups": ["ops"],
    }
    assert config_hash(on) == config_hash(cfg)  # auth is operational


@pytest.mark.parametrize(
    ("auth", "message"),
    [
        # any client could send the header with nobody signing them in
        ({"groups_header": "X-Forwarded-Groups"}, "needs auth.mode: trusted_header"),
        ({**GROUPS, "groups_header": "x-remote-user"}, "must differ from auth.header"),
        (
            {**GROUPS, "groups_header": "X-Corelata-Proxy-Secret"},
            "must differ from X-Corelata-Proxy-Secret",
        ),
        ({**GROUPS, "groups_header": "bad header"}, "HTTP header name"),
        ({"mode": "trusted_header", "admin_groups": ["ops"]}, "admin_groups needs groups_header"),
        ({**GROUPS, "groups_delimiter": ""}, "one printable ASCII character"),
        ({**GROUPS, "groups_delimiter": ",;"}, "one printable ASCII character"),
        ({**GROUPS, "groups_delimiter": " "}, "one printable ASCII character"),
        ({**GROUPS, "groups_delimiter": "\t"}, "one printable ASCII character"),
        ({**GROUPS, "groups_delimiter": "a"}, "not a letter, a digit or -"),
        ({**GROUPS, "groups_delimiter": "7"}, "not a letter, a digit or -"),
        ({**GROUPS, "groups_delimiter": "-"}, "not a letter, a digit or -"),
        ({**GROUPS, "groups_delimiter": "é"}, "one printable ASCII character"),
        ({**GROUPS, "admin_groups": ["ops,sec"]}, "contains the delimiter"),
        ({**GROUPS, "admin_groups": [" ops"]}, "space or tab at either end"),
        ({**GROUPS, "admin_groups": [""]}, "empty"),
        ({**GROUPS, "admin_groups": ["o\nps"]}, "control character"),
    ],
)
def test_project_group_settings_are_checked_when_the_config_is_read(make_config, auth, message):
    """The rules hold in the model itself, not only in validate_config: the API's OpenAPI
    document and the tests build configs without load_config."""
    with pytest.raises(ValidationError, match=message):
        CorelataConfig.model_validate({**BASE_CONFIG, "auth": auth})


def test_project_group_settings_load(tmp_path):
    path = _write(
        tmp_path,
        {**BASE_CONFIG, "auth": {**GROUPS, "groups_delimiter": ";", "admin_groups": ["ops"]}},
    )
    cfg, issues = load_config(path)
    assert (cfg.auth.groups_header, cfg.auth.groups_delimiter, cfg.auth.admin_groups) == (
        "X-Forwarded-Groups",
        ";",
        ["ops"],
    )
    assert issues == []
    path = _write(tmp_path, {**BASE_CONFIG, "auth": {"groups_header": "X-Forwarded-Groups"}})
    with pytest.raises(ConfigError, match="auth: .*needs auth.mode: trusted_header"):
        load_config(path)


# CRL-235: operators start from the bundle's example file, so each optional block it documents
# must load once uncommented. (first line of the block, exact up to the end of its key)
_EXAMPLE_BLOCKS = {
    "backends.local.stream": "    # stream: false",
    "backends.local.total_timeout_s": "    # total_timeout_s: 1800",
    "models.ranker": "  # ranker:  ",  # the model; the role below has "{" after the colon
    "roles.profiler": "  # profiler: { model: strong }",
    "roles.structurer": "  # structurer: { model: strong }",
    "roles.verifier": "  # verifier: { model: strong }",
    "roles.ranker": "  # ranker: { model: ranker }",
    "pipeline.prior_judgments": "  # prior_judgments: {",
    "pipeline.likelihood_probe": "  # likelihood_probe: { samples: 3 }",
    "pipeline.ranking": "  # ranking: { writer_budget_tokens: 4000, batch_units: 32 }",
    "retry": "# retry:  ",
    "audit.store_llm_io": "  # store_llm_io: true",  # inside the active audit block (CRL-291)
}


def _uncomment(lines: list[str], prefix: str) -> list[str]:
    """Drop the `# ` after the indent of the one line starting with `prefix`, and of the
    comment lines indented deeper under it."""
    hits = [i for i, line in enumerate(lines) if line.startswith(prefix)]
    assert len(hits) == 1, f"{prefix!r} matched {len(hits)} lines"
    out = list(lines)
    first = out[hits[0]]
    indent = first[: len(first) - len(first.lstrip())]
    i = hits[0]
    while True:
        line = out[i]
        out[i] = indent + line[len(indent) + 2 :]
        i += 1
        nxt = out[i] if i < len(out) else ""
        if not (nxt.startswith(indent + "#  ") and not nxt.startswith(indent + "# #")):
            break
    return out


def _example_config(text: str, tmp_path: Path) -> CorelataConfig:
    raw = yaml.safe_load(text)
    raw["standards"]["packs_dir"] = str(tmp_path)  # the bundle's /etc/corelata/packs
    cfg = CorelataConfig.model_validate(raw)
    assert [i for i in validate_config(cfg) if i.level == "error"] == []
    return cfg


def test_deploy_example_loads_with_every_optional_block_uncommented(tmp_path):
    path = Path(__file__).parents[2] / "deploy" / "config" / "corelata.example.yaml"
    text = path.read_text(encoding="utf-8")

    plain = _example_config(text, tmp_path)  # as installed: every new line is a comment
    assert plain.roles.verifier is None and plain.roles.ranker is None
    assert plain.roles.profiler is None and plain.roles.structurer is None
    assert plain.pipeline.likelihood_probe.samples == 0
    assert "ranker" not in plain.models and not plain.backends["local"].stream
    assert plain.audit.sink == "file"  # CRL-291: a new install keeps the access audit in a file

    lines = text.splitlines()
    for prefix in _EXAMPLE_BLOCKS.values():
        lines = _uncomment(lines, prefix)
    # `stream: false` is the documented default; total_timeout_s needs the true it describes
    uncommented = "\n".join(lines).replace("    stream: false", "    stream: true", 1)
    cfg = _example_config(uncommented + "\n", tmp_path)

    assert cfg.backends["local"].stream is True
    assert cfg.backends["local"].total_timeout_s == 1800
    assert cfg.models["ranker"].kind.value == "rerank"
    assert cfg.models["ranker"].context_window == 8192
    assert cfg.roles.verifier is not None and cfg.roles.verifier.model == "strong"
    assert cfg.roles.ranker is not None and cfg.roles.ranker.model == "ranker"
    assert cfg.roles.profiler is not None and cfg.roles.structurer is not None
    assert cfg.pipeline.likelihood_probe.samples == 3
    assert cfg.pipeline.ranking.writer_budget_tokens == 4000
    assert cfg.pipeline.ranking.batch_units == 32
    assert cfg.pipeline.prior_judgments.max_reports == 3
    assert (cfg.retry.max_attempts, cfg.retry.outage_wait_s) == (4, 900)
    assert cfg.audit.store_llm_io is True


# --- CRL-276: TLS -------------------------------------------------------------------------------


def test_tls_paths_resolve_relative_to_the_config_file(tmp_path):
    for name in ("site-ca.pem", "own-ca.pem"):
        trustme.CA().cert_pem.write_to_path(tmp_path / name)
    leaf = trustme.CA().issue_cert("client")
    leaf.cert_chain_pems[0].write_to_path(tmp_path / "client.crt")
    leaf.private_key_pem.write_to_path(tmp_path / "client.key")
    backend = {
        "base_url": "https://models:8000/v1",
        "ca_file": "own-ca.pem",
        "client_cert": "client.crt",
        "client_key": "client.key",
    }
    data = {**BASE_CONFIG, "backends": {"fake": backend}, "tls": {"ca_file": "site-ca.pem"}}
    cfg, issues = load_config(_write(tmp_path, data))
    assert issues == []
    assert cfg.tls.ca_file == (tmp_path / "site-ca.pem").resolve()
    fake = cfg.backends["fake"]
    assert fake.ca_file == (tmp_path / "own-ca.pem").resolve()
    assert fake.client_cert == (tmp_path / "client.crt").resolve()
    assert fake.client_key == (tmp_path / "client.key").resolve()


def test_an_unreadable_ca_file_fails_the_config_by_name(tmp_path, make_config, monkeypatch):
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    (tmp_path / "junk.pem").write_text("-----BEGIN NOTHING-----\n", encoding="utf-8")
    data = {
        **BASE_CONFIG,
        "backends": {"fake": {"base_url": "https://m/v1", "ca_file": "junk.pem"}},
        "tls": {"ca_file": "missing.pem"},
    }
    with pytest.raises(ConfigError) as e:
        load_config(_write(tmp_path, data))
    message = str(e.value)
    assert "tls.ca_file: cannot read" in message and "missing.pem" in message
    assert "(and 1 more problem)" in message  # the backend's junk.pem is the second
    cfg = make_config(
        backends={"fake": {"base_url": "https://m/v1", "ca_file": str(tmp_path / "junk.pem")}}
    )
    [issue] = validate_config(cfg)
    assert issue.level == "error"
    assert issue.message == (
        f"backends.fake.ca_file: {tmp_path / 'junk.pem'} holds no PEM certificate "
        "(-----BEGIN CERTIFICATE-----)"
    )


def test_a_client_key_needs_a_client_cert(tmp_path):
    data = {**BASE_CONFIG, "backends": {"fake": {"base_url": "https://m/v1", "client_key": "k"}}}
    with pytest.raises(ConfigError, match="client_key needs client_cert"):
        load_config(_write(tmp_path, data))


def test_no_setting_turns_verification_off(tmp_path):
    for section, extra in (
        ("tls", {"verify": False}),
        ("tls", {"insecure": True}),
        ("backends", {"verify": False}),
        ("backends", {"tls_verify": False}),
    ):
        if section == "tls":
            data = {**BASE_CONFIG, "tls": {"ca_file": None, **extra}}
        else:
            backend = {**BASE_CONFIG["backends"]["fake"], **extra}
            data = {**BASE_CONFIG, "backends": {"fake": backend}}
        with pytest.raises(ConfigError, match="Extra inputs are not permitted"):
            load_config(_write(tmp_path, data))


def test_tls_settings_leave_the_hash_and_the_snapshot(make_config, tmp_path):
    plain = make_config()
    backend = {
        **BASE_CONFIG["backends"]["fake"],
        "ca_file": "ca.pem",
        "client_cert": "c.crt",
        "client_key": "c.key",
    }
    tls = make_config(backends={"fake": backend}, tls={"ca_file": "site.pem"})
    assert config_hash(tls) == config_hash(plain)
    snapshot = plain.model_dump(mode="json")
    assert "tls" not in snapshot and "ca_file" not in snapshot["backends"]["fake"]
    assert make_config(tls=None).tls.ca_file is None
    assert validate_config(make_config(tls={"ca_file": None})) == []


def test_keeping_summaries_leaves_the_config_hash(make_config):
    """CRL-338: whether a run reads a kept summary changes what it sends, not what it is."""
    from corelata.config import config_hash

    off = make_config(pipeline={"reuse_digests": False})
    assert make_config().pipeline.reuse_digests and not off.pipeline.reuse_digests
    assert config_hash(off) == config_hash(make_config())
