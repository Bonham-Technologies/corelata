"""CRL-3: the API and the engine pin the same bonham-keel wheel (R-CRL3-6)."""

import tomllib
from importlib.metadata import version
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def keel_url(project: str) -> str:
    deps = tomllib.loads((ROOT / project / "pyproject.toml").read_text())["project"]["dependencies"]
    [pin] = [d for d in deps if d.startswith("bonham-keel")]
    return pin.split(" @ ", 1)[1]


def test_the_api_pins_the_engines_bonham_keel_wheel():
    url = keel_url("api")
    assert url == keel_url("engine")
    assert url.endswith(f"/bonham_keel-{version('bonham-keel')}-py3-none-any.whl")
