"""The bonham-keel wheel Corelata pins (CRL-3, R-CRL3-6), as the locks record it.

Prints one JSON object (name, version, url, file, sha256) read from api/uv.lock, the lock the
app image is built from, after checking that engine/uv.lock records the same wheel and that the
URL is a bonham-keel release asset. Exits 1 with one line on stderr otherwise.
Usage: python3 deploy/keel_wheel.py [REPO]   (default: this file's repository)
"""

import json
import re
import sys
from pathlib import Path

if sys.version_info < (3, 11):  # tomllib; stock macOS python3 is older
    sys.exit("error: deploy/keel_wheel.py needs Python 3.11 or newer; put a newer python3 first on PATH")

import tomllib  # noqa: E402

NAME = "bonham-keel"
URL = re.compile(
    r"https://github\.com/Bonham-Technologies/bonham-keel/releases/download/"
    r"v(?P<version>\d+\.\d+\.\d+)/(?P<file>bonham_keel-(?P=version)-py3-none-any\.whl)"
)


class LockError(Exception):
    pass


def locked(lock: Path) -> dict[str, str]:
    packages = [p for p in tomllib.loads(lock.read_text())["package"] if p["name"] == NAME]
    if len(packages) != 1:
        raise LockError(f"{lock}: expected one {NAME} package, found {len(packages)}")
    [package] = packages
    wheels = package.get("wheels", [])
    if len(wheels) != 1:
        raise LockError(f"{lock}: expected one {NAME} wheel, found {len(wheels)}")
    url, digest = wheels[0]["url"], wheels[0].get("hash", "")
    found = URL.fullmatch(url)
    if not found or package["source"] != {"url": url}:
        raise LockError(f"{lock}: {NAME} does not come from a release wheel URL: {url}")
    if found["version"] != package["version"]:
        raise LockError(f"{lock}: {NAME} {package['version']} is locked from {url}")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise LockError(f"{lock}: the {NAME} wheel has no SHA-256")
    return {
        "name": NAME,
        "version": found["version"],
        "url": url,
        "file": found["file"],
        "sha256": digest.removeprefix("sha256:"),
    }


def wheel(repo: Path) -> dict[str, str]:
    api, engine = locked(repo / "api" / "uv.lock"), locked(repo / "engine" / "uv.lock")
    if api != engine:
        raise LockError(f"api/uv.lock and engine/uv.lock record different {NAME} wheels")
    return api


def main(argv: list[str]) -> int:
    repo = Path(argv[1]) if len(argv) > 1 else Path(__file__).resolve().parents[1]
    try:
        print(json.dumps(wheel(repo)))
    except (LockError, OSError, KeyError, tomllib.TOMLDecodeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
