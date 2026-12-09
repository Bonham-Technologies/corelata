"""Check deploy/keel_wheel.py (CRL-3): on this repository it names the wheel both pyproject
files pin, with the lock's SHA-256, and it refuses locks that disagree or that do not take the
wheel from a bonham-keel release by hash. Needs only Python 3.11+."""

import re
import sys
import tempfile
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "deploy"))
import keel_wheel  # noqa: E402

GOOD = "https://github.com/Bonham-Technologies/bonham-keel/releases/download/v1.2.3/bonham_keel-1.2.3-py3-none-any.whl"
HASH = "sha256:" + "a" * 64


def lock(url: str = GOOD, digest: str = HASH, version: str = "1.2.3", copies: int = 1) -> str:
    package = f'''
[[package]]
name = "bonham-keel"
version = "{version}"
source = {{ url = "{url}" }}
wheels = [
    {{ url = "{url}", hash = "{digest}" }},
]
'''
    return 'version = 1\n' + package * copies + '\n[[package]]\nname = "other"\nversion = "1"\n'


def refuses(api: str, engine: str, message: str) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        for name, text in (("api", api), ("engine", engine)):
            (Path(tmp) / name).mkdir()
            (Path(tmp) / name / "uv.lock").write_text(text)
        try:
            keel_wheel.wheel(Path(tmp))
        except keel_wheel.LockError as e:
            assert re.search(message, str(e)), (message, str(e))
        else:
            raise AssertionError(f"accepted locks that should fail with {message!r}")


def pins() -> set[str]:
    urls = set()
    for project in ("engine", "api"):
        deps = tomllib.loads((REPO / project / "pyproject.toml").read_text())["project"]["dependencies"]
        urls |= {d.split(" @ ", 1)[1] for d in deps if d.startswith("bonham-keel")}
    return urls


found = keel_wheel.wheel(REPO)
assert pins() == {found["url"]}, (pins(), found)
assert found["file"] == found["url"].rsplit("/", 1)[1] == f"bonham_keel-{found['version']}-py3-none-any.whl"
assert re.fullmatch(r"[0-9a-f]{64}", found["sha256"]), found

with tempfile.TemporaryDirectory() as tmp:
    for name in ("api", "engine"):
        (Path(tmp) / name).mkdir()
        (Path(tmp) / name / "uv.lock").write_text(lock())
    assert keel_wheel.wheel(Path(tmp)) == {
        "name": "bonham-keel", "version": "1.2.3", "url": GOOD,
        "file": "bonham_keel-1.2.3-py3-none-any.whl", "sha256": "a" * 64,
    }
refuses(lock(), lock(digest="sha256:" + "b" * 64), "record different")
refuses(lock(digest=""), lock(digest=""), "no SHA-256")
refuses(lock(url=GOOD.replace("github.com", "example.com")), lock(), "release wheel URL")
refuses(lock(version="1.2.4"), lock(version="1.2.4"), "1.2.4 is locked from")
refuses(lock(copies=2), lock(), "expected one bonham-keel package, found 2")
refuses('version = 1\n[[package]]\nname = "other"\nversion = "1"\n', lock(), "found 0")
assert keel_wheel.main(["keel_wheel.py", str(REPO)]) == 0
assert keel_wheel.main(["keel_wheel.py", "/nonexistent"]) == 1
print("ok: deploy/keel_wheel.py")
