#!/usr/bin/env bash
# Checks a built bundle: its transfer checksum, its own SHA256SUMS, every file the operator
# guide promises, the versions in the compose files, the images' tags, the bonham-keel wheel
# against both uv.lock files, the SBOMs, and that the compose files resolve.
# Usage: deploy/tests/check-bundle.sh corelata-V-linux-amd64.tar
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
tar_file=$(cd "$(dirname "${1:?usage: check-bundle.sh TAR}")" && pwd)/$(basename "$1")
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
fail() { echo "FAIL: $(basename "$tar_file"): $*" >&2; exit 1; }
sha256() { if command -v sha256sum >/dev/null; then sha256sum "$@"; else shasum -a 256 "$@"; fi; }

(cd "$(dirname "$tar_file")" && sha256 -c "$(basename "$tar_file").sha256" >/dev/null) \
  || fail "the .sha256 file does not match"
tar -xf "$tar_file" -C "$work"
dirs=("$work"/corelata-*)
if [ ${#dirs[@]} -ne 1 ] || [ ! -d "${dirs[0]}" ]; then fail "must extract to one corelata-<version>/ directory"; fi
b=${dirs[0]}
version=$(cat "$b/VERSION")
[ "$(basename "$b")" = "corelata-$version" ] || fail "the directory and VERSION disagree"
[ "$(basename "$tar_file")" = "corelata-$version-linux-amd64.tar" ] || fail "the file name and VERSION disagree"
(cd "$b" && sha256 -c SHA256SUMS >/dev/null) || fail "SHA256SUMS does not verify"
# SHA256SUMS lists every shipped file (and only those), so a file added later cannot go unchecked
(cd "$b" && find . -type f ! -name SHA256SUMS | LC_ALL=C sort) >"$work/shipped.txt"
sed 's/^[^ ]*  //' "$b/SHA256SUMS" | LC_ALL=C sort >"$work/listed.txt"
diff "$work/shipped.txt" "$work/listed.txt" >&2 || fail "SHA256SUMS does not list exactly the shipped files (diff above)"
for f in install.sh backup.sh restore.sh; do [ -x "$b/$f" ] || fail "$f is missing or not executable"; done
for f in compose.yaml compose.demo.yaml config/corelata.example.yaml config/corelata.demo.yaml \
  config/packs.example/icd203-base/pack.yaml examples/varna-port.txt \
  operator-guide.md manifest.json images/app.tar images/postgres.tar engine.sh \
  podman/corelata.network podman/corelata-pgdata.volume podman/corelata-files.volume \
  podman/corelata-postgres.container podman/corelata-migrate.container \
  podman/corelata-worker.container podman/corelata-api.container \
  sbom/app.cdx.json sbom/postgres.cdx.json sbom/web.cdx.json; do
  [ -s "$b/$f" ] || fail "$f is missing or empty"
done
# the files install.sh creates and the operator edits are not shipped, so SHA256SUMS never names them
for f in config/corelata.yaml config/packs .env .engine .podman-scope podman.env; do [ ! -e "$b/$f" ] || fail "$f must not be in the bundle"; done
# CRL-215: the Podman units run the images the bundle loads (the app's tag is rendered at install)
grep -qx "Image=docker.io/library/postgres:16-alpine" "$b/podman/corelata-postgres.container" \
  || fail "podman/corelata-postgres.container does not run docker.io/library/postgres:16-alpine"
for f in migrate worker api; do
  grep -qx "Image=docker.io/corelata/app:@VERSION@" "$b/podman/corelata-$f.container" \
    || fail "podman/corelata-$f.container does not run docker.io/corelata/app:@VERSION@"
done
if grep -q 'CORELATA_VERSION' "$b"/compose*.yaml; then fail "a compose file still names CORELATA_VERSION"; fi
grep -q "corelata/app:$version" "$b/compose.yaml" || fail "compose.yaml does not name corelata/app:$version"
[ -z "$(find "$b" -name '._*' -o -name '.DS_Store')" ] || fail "macOS metadata files are in the bundle"
for d in config examples; do # the containers (uid 10001) read them through bind mounts
  [ -z "$(find "$b/$d" ! -perm -o=r)" ] || fail "a file under $d/ is not world-readable"
  [ -z "$(find "$b/$d" -type d ! -perm -o=x)" ] || fail "a directory under $d/ is not world-searchable"
done
cmp -s "$b/config/corelata.example.yaml" "$here/../config/corelata.example.yaml" \
  || fail "config/corelata.example.yaml differs from deploy/config/"
# bytecode a local test run left next to the engine's pack is not part of the pack
diff -r -x __pycache__ -x '*.pyc' "$b/config/packs.example/icd203-base" \
  "$here/../../engine/corelata/standards/packs/icd203-base" >/dev/null \
  || fail "config/packs.example/icd203-base differs from the engine's built-in pack"
# CRL-3: wheels/ holds exactly the bonham-keel wheel both locks record, by hash
keel=$(python3 "$here/../keel_wheel.py" "$here/../..") || fail "the bonham-keel wheel in the locks (see above)"
python3 - "$b" "$version" "$tar_file" "$keel" <<'PY' || fail "owners, manifest, image tags, wheels or SBOMs (see above)"
import hashlib, json, sys, tarfile
from pathlib import Path
b, version, keel = Path(sys.argv[1]), sys.argv[2], json.loads(sys.argv[4])
with tarfile.open(sys.argv[3]) as bundle:  # root-owned, so `sudo tar -xf` maps no local account
    for m in bundle:
        assert (m.uid, m.gid) == (0, 0) and m.uname in ("", "root") and m.gname in ("", "root"), (
            m.name, m.uid, m.gid, m.uname, m.gname)
manifest = json.loads((b / "manifest.json").read_text())
assert manifest["version"] == version, manifest["version"]
assert manifest["platform"] == "linux/amd64"
assert manifest["packs"] == ["icd203-base"], manifest["packs"]
pin = manifest["postgres_image"]  # CRL-115: the database image is pinned by digest
assert pin.startswith("postgres:16-alpine@sha256:") and len(pin) == len("postgres:16-alpine@sha256:") + 64, pin
[postgres] = [i for i in manifest["images"] if i["file"] == "images/postgres.tar"]
assert any(d.endswith(pin.split("@")[1]) for d in postgres["repo_digests"]), (pin, postgres["repo_digests"])
expected = {"app.tar": f"corelata/app:{version}", "postgres.tar": "postgres:16-alpine"}
for archive, tag in expected.items():
    with tarfile.open(b / "images" / archive) as t:
        tags = [tag for entry in json.load(t.extractfile("manifest.json")) for tag in entry.get("RepoTags") or []]
    assert any(t in (tag, f"docker.io/library/{tag}") for t in tags), (archive, tags)
    assert any(i["file"] == f"images/{archive}" for i in manifest["images"]), archive
wheels = sorted(p.relative_to(b).as_posix() for p in (b / "wheels").rglob("*") if p.is_file())
assert wheels == [f"wheels/{keel['file']}"], (wheels, keel["file"])
digest = hashlib.sha256((b / wheels[0]).read_bytes()).hexdigest()
assert digest == keel["sha256"], (wheels[0], digest, "uv.lock:", keel["sha256"])
assert manifest["bonham-keel"] == {"version": keel["version"], "file": wheels[0], "sha256": digest}, manifest.get("bonham-keel")
for sbom in (b / "sbom").glob("*.cdx.json"):
    assert json.loads(sbom.read_text())["bomFormat"] == "CycloneDX", sbom
PY
(cd "$b" && CORELATA_DB_PASSWORD=check docker compose --env-file /dev/null -f compose.yaml config -q) \
  || fail "compose.yaml does not resolve"
echo "ok: $(basename "$tar_file")"
