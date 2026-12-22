#!/usr/bin/env bash
# The FIPS test (CRL-281): the engine's tests and one report with OpenSSL's FIPS provider on, in
# deploy/tests/fips.Dockerfile's image. It proves nothing about validation, only that the engine
# asks OpenSSL for nothing the provider refuses. Needs Docker and the network; about 25 minutes.
set -euo pipefail
repo=$(cd "$(dirname "$0")/../.." && pwd)
die() { echo "fips: error: $*" >&2; exit 1; }
step() { echo; echo "== $*"; }

name=corelata-fipstest-$$
postgres=$(sed -n 's/^POSTGRES_TAG=//p' "$repo/deploy/bundle.sh")@$(sed -n 's/^POSTGRES_IMAGE=.*@//p' "$repo/deploy/bundle.sh")
cleanup() {
  set +e
  docker rm -f "$name-db" "$name" >/dev/null 2>&1
  docker network rm "$name" >/dev/null 2>&1
  docker image rm -f "$name" >/dev/null 2>&1
}
trap cleanup EXIT

step "1. build the image: OpenSSL's FIPS provider on the app image's base"
# linux/amd64, as deploy/bundle.sh: the only platform the image ships for
build() { docker build --platform linux/amd64 -t "$name" - <"$repo/deploy/tests/fips.Dockerfile"; }
# once more after a pause: the build downloads OpenSSL's source and Debian packages
build || { sleep 30; build; } || die "the image did not build (a failed download? run it again)"

step "2. start Postgres"
docker network create "$name" >/dev/null
docker run -d --name "$name-db" --network "$name" --network-alias postgres \
  -e POSTGRES_USER=corelata -e POSTGRES_PASSWORD=corelata "$postgres" >/dev/null
docker run -d --name "$name" --network "$name" -e CI=true \
  -e CORELATA_TEST_DATABASE_URL=postgresql://corelata:corelata@postgres:5432/postgres \
  "$name" sleep infinity >/dev/null
for _ in $(seq 60); do
  docker exec "$name-db" pg_isready -h 127.0.0.1 -U corelata >/dev/null 2>&1 && break
  sleep 1
done
docker exec "$name-db" pg_isready -h 127.0.0.1 -U corelata >/dev/null || die "Postgres did not start"

step "3. install the engine from its lock file"
git -C "$repo" ls-files -z | tar -C "$repo" --null -T - -c | docker exec -i "$name" tar -x
docker exec -w /home/tester/engine "$name" uv sync --frozen --all-groups

in_engine() { docker exec -i -w /home/tester/engine "$name" uv run --frozen "$@"; }

step "4. the provider is on, in the image's own Python"
in_engine python - <<'PY'
import _hashlib
import hashlib
import ssl
import sys

assert sys.base_prefix == "/usr/local", f"not the image's Python: {sys.base_prefix}"
assert _hashlib.get_fips_mode() == 1, "OpenSSL does not ask for FIPS algorithms"
hashlib.sha256(b"")
hashlib.md5(b"", usedforsecurity=False)
try:
    hashlib.md5(b"")
except ValueError as e:
    print(f"{ssl.OPENSSL_VERSION}: MD5 is refused ({e})")
else:
    raise SystemExit("MD5 is not refused: the tests would prove nothing")
PY

step "5. the engine's tests"
in_engine pytest

step "6. one report from the synthetic model"
docker exec -d -w /home/tester/engine "$name" uv run --frozen corelata fake-openai
# the demo's config with this container's model server and the engine's own packs
sed -e 's#http://fake-openai:#http://127.0.0.1:#' -e 's#packs_dir: /etc/corelata/packs, ##' \
  "$repo/deploy/config/corelata.demo.yaml" | docker exec -i "$name" sh -c 'cat >fips.yaml'
for _ in $(seq 30); do
  in_engine python -c 'import socket; socket.create_connection(("127.0.0.1", 8000), 1)' 2>/dev/null && break
  sleep 1
done
in_engine corelata run ../docs/examples/varna-port.txt --config ../fips.yaml --out ../out \
  --statement "Varna port capacity expansion matters to shippers"
docker exec "$name" test -s out/report.pdf || die "the run left no report.pdf"
echo
echo "fips: passed"
