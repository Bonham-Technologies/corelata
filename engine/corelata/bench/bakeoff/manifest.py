"""The bake-off's two suites (CRL-250) and their manifests, which follow the Bonham Technologies
bake-off methodology's manifest schema (`suite-manifest.schema.json`, a copy kept beside them).
The schema is checked here, offline, by a validator that knows exactly the keywords that schema
uses, so loading a manifest never needs a network or a JSON Schema library."""

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from corelata.bench import BAKEOFF_SCENARIOS_DIR, scenario_dirs
from corelata.scenarios import load_scenario
from corelata.schema import RunKind

SUITES_DIR = Path(__file__).parent
SCHEMA_PATH = SUITES_DIR / "suite-manifest.schema.json"
# the keywords `schema_errors` reads; a schema with any other is refused, not half checked
SCHEMA_KEYWORDS = frozenset(
    {
        "$schema",
        "title",
        "description",
        "type",
        "required",
        "properties",
        "additionalProperties",
        "items",
        "minItems",
        "enum",
        "const",
        "pattern",
        "minLength",
        "minimum",
        "allOf",
        "if",
        "then",
    }
)


class ManifestError(ValueError):
    """A suite manifest that is missing or breaks the schema; the message names the file."""


@dataclass(frozen=True)
class Job:
    """One bake-off job: its ledger role, its manifest and the scenarios it plays."""

    name: str
    kind: RunKind
    manifest_file: str


JOBS: tuple[Job, ...] = (
    Job("drafting", RunKind.REPORT, "corelata-drafting.json"),
    Job("auditing", RunKind.CHECK, "corelata-auditing.json"),
)


def _is_type(value: Any, kind: str) -> bool:
    if kind == "object":
        return isinstance(value, dict)
    if kind == "array":
        return isinstance(value, list)
    if kind == "string":
        return isinstance(value, str)
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "number":
        return isinstance(value, int | float) and not isinstance(value, bool)
    raise ManifestError(f"schema type '{kind}' is not one the validator knows")


def schema_errors(value: Any, schema: dict[str, Any], where: str = "$") -> list[str]:
    """Where `value` breaks `schema`, one line each; empty when it is valid. Only the keywords in
    `SCHEMA_KEYWORDS` are read, `if`/`then` only inside `allOf`, as the manifest schema uses
    them."""
    unknown = sorted(set(schema) - SCHEMA_KEYWORDS)
    if unknown:
        raise ManifestError(f"schema keyword {', '.join(unknown)} is not one the validator knows")
    if "type" in schema and not _is_type(value, schema["type"]):
        return [f"{where}: expected {schema['type']}"]
    errors: list[str] = []
    if "const" in schema and value != schema["const"]:
        errors.append(f"{where}: must be {json.dumps(schema['const'])}")
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{where}: must be one of {', '.join(map(json.dumps, schema['enum']))}")
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0):
            errors.append(f"{where}: must not be empty")
        if "pattern" in schema and re.search(schema["pattern"], value) is None:
            errors.append(f"{where}: must match {schema['pattern']}")
    if "minimum" in schema and _is_type(value, "number") and value < schema["minimum"]:
        errors.append(f"{where}: must be at least {schema['minimum']}")
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            errors.append(f"{where}: needs at least {schema['minItems']} item(s)")
        for i, item in enumerate(value):
            errors += schema_errors(item, schema.get("items", {}), f"{where}[{i}]")
    if isinstance(value, dict):
        errors += _object_errors(value, schema, where)
    return errors


def _object_errors(value: dict[str, Any], schema: dict[str, Any], where: str) -> list[str]:
    errors = [f"{where}: missing {key}" for key in schema.get("required", []) if key not in value]
    properties = schema.get("properties", {})
    for key, item in value.items():
        if key in properties:
            errors += schema_errors(item, properties[key], f"{where}.{key}")
        elif schema.get("additionalProperties", True) is False:
            errors.append(f"{where}: unknown key {key}")
    for branch in schema.get("allOf", []):
        if not schema_errors(value, branch["if"], where):
            errors += schema_errors(value, branch["then"], where)
    return errors


def load_manifest(path: Path, schema: dict[str, Any] | None = None) -> dict[str, Any]:
    """A manifest, checked against the schema."""
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ManifestError(f"{path.name}: cannot read: {e}") from e
    if schema is None:
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    errors = schema_errors(manifest, schema)
    if errors:
        raise ManifestError(f"{path.name}: {errors[0]}")
    return manifest


def load_manifests(directory: Path = SUITES_DIR) -> dict[str, dict[str, Any]]:
    """Job name -> its manifest. Both jobs run in one bench, so their settings must match."""
    manifests = {job.name: load_manifest(directory / job.manifest_file) for job in JOBS}
    for job in JOBS:
        if manifests[job.name]["job"] != job.name:
            raise ManifestError(f"{job.manifest_file}: job must be {job.name}")
    if len({json.dumps(m["settings"], sort_keys=True) for m in manifests.values()}) > 1:
        raise ManifestError("the drafting and auditing manifests must fix the same settings")
    return manifests


def suite_files(job: Job, directory: Path = BAKEOFF_SCENARIOS_DIR) -> list[Path]:
    """The scenario files a job plays, in the order the bench plays them."""
    return [
        path
        for d in scenario_dirs(directory)
        for path in sorted(d.glob("*.yaml"))
        if load_scenario(path).kind is job.kind
    ]


def suite_digest(job: Job, manifest: dict[str, Any], files: list[Path] | None = None) -> str:
    """A digest of what a suite version fixes: every scenario file the job plays, and the
    manifest's metrics, floor, grader and settings. A change to any of them without a new
    `suite_version` fails the digest test (`tests/bench/test_bakeoff.py`)."""
    digest = hashlib.sha256()
    for path in suite_files(job) if files is None else files:
        digest.update(path.name.encode("utf-8") + b"\0" + path.read_bytes() + b"\0")
    fixed = {key: manifest[key] for key in ("metrics", "quality_floor", "grader", "settings")}
    digest.update(json.dumps(fixed, sort_keys=True).encode("utf-8"))
    return digest.hexdigest()
