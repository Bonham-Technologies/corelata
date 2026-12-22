#!/usr/bin/env bash
# Tests install.sh against a minimal fake bundle and a stub `docker` that records its calls.
# No images and no Docker daemon are needed. Usage: deploy/tests/test-install.sh
set -euo pipefail
deploy=$(cd "$(dirname "$0")/.." && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
fail() { echo "FAIL: $*" >&2; exit 1; }
mode_of() { stat -c %a "$1" 2>/dev/null || stat -f %Lp "$1"; }
# what an operator with mutual TLS adds to the config/ of bundle $1 (CRL-300), and what it must
# still be after install.sh: a private key, whatever its name, is never opened to other users
add_tls() {
  (
    umask 077
    mkdir -p "$1/config/tls"
    for f in corelata.key client.pem tls/other.key; do printf 'not a real key\n' >"$1/config/$f"; done
    printf 'a CA\n' >"$1/config/site-ca.pem"
  )
  chmod 400 "$1/config/corelata.key"
  chmod 644 "$1/config/site-ca.pem"
}
check_tls() {  # $1 the bundle, $2 the case
  [ "$(mode_of "$1/config/corelata.key")" = 400 ] || fail "$2: corelata.key is $(mode_of "$1/config/corelata.key"), not 400"
  [ "$(mode_of "$1/config/client.pem")" = 600 ] || fail "$2: client.pem is $(mode_of "$1/config/client.pem"), not 600"
  [ "$(mode_of "$1/config/tls")" = 700 ] || fail "$2: tls/ is $(mode_of "$1/config/tls"), not 700"
  [ "$(mode_of "$1/config/tls/other.key")" = 600 ] || fail "$2: tls/other.key is $(mode_of "$1/config/tls/other.key"), not 600"
  [ "$(mode_of "$1/config/site-ca.pem")" = 644 ] || fail "$2: site-ca.pem is $(mode_of "$1/config/site-ca.pem"), not 644"
  [ -z "$(find "$1/config/corelata.yaml" "$1/config/packs" ! -perm -o=r)" ] || fail "$2: the config or a pack is not world-readable"
  [ -z "$(find "$1/config" "$1/config/packs" -type d ! -name tls ! -path '*/tls/*' ! -perm -o=x)" ] || fail "$2: a directory the containers need is not world-searchable"
  for f in client.pem corelata.key tls; do
    grep -qx "  config/$f" "$work/out" || fail "$2: config/$f is not listed as left alone: $(cat "$work/out")"
  done
  if grep -qx "  config/site-ca.pem" "$work/out"; then fail "$2: a readable CA is listed as left alone"; fi
}
# true when the YAML file $1 has a top-level audit block whose sink is file (CRL-291)
file_sink() {
  awk '/^audit:/ { a = 1; if ($0 ~ /sink:[[:space:]]*file([^A-Za-z0-9_]|$)/) f = 1; next }
       a && /^[^[:space:]#]/ { a = 0 }
       a && /^[[:space:]]+sink:[[:space:]]*file([[:space:]#]|$)/ { f = 1 }
       END { exit !f }' "$1"
}

mkdir -p "$work/bin"
cat >"$work/bin/sha256" <<'EOF'
#!/usr/bin/env bash
if command -v sha256sum >/dev/null; then exec sha256sum "$@"; else exec shasum -a 256 "$@"; fi
EOF
cat >"$work/bin/docker" <<'EOF'
#!/usr/bin/env bash
echo "$*" >>"$DOCKER_LOG"
if [ "$1 $2" = "compose version" ]; then echo "${STUB_COMPOSE_VERSION:-2.29.1}"; fi
EOF
chmod +x "$work/bin/docker" "$work/bin/sha256"
export PATH="$work/bin:$PATH"

new_bundle() {  # a fresh bundle directory, checksummed as bundle.sh does; prints its path
  local b
  b=$(mktemp -d "$work/bundle-XXXXXX")
  mkdir -p "$b/images" "$b/wheels" "$b/config/packs.example/icd203-base"
  cp "$deploy/install.sh" "$deploy/backup.sh" "$deploy/restore.sh" "$b/"
  echo app >"$b/images/app.tar"
  echo postgres >"$b/images/postgres.tar"
  echo wheel >"$b/wheels/bonham_keel-0.0.0-py3-none-any.whl"
  echo "name: icd203-base" >"$b/config/packs.example/icd203-base/pack.yaml"
  cp "$deploy/config/corelata.example.yaml" "$deploy/config/corelata.demo.yaml" "$b/config/"
  cp "$deploy/compose.yaml" "$deploy/compose.demo.yaml" "$b/"
  echo "# operator guide" >"$b/operator-guide.md"
  echo '{}' >"$b/manifest.json"
  echo 0.0.0-test >"$b/VERSION"
  # shellcheck disable=SC2094  # find skips SHA256SUMS, so it is not read while written
  (cd "$b" && find . -type f ! -name SHA256SUMS -print0 | sort -z | xargs -0 sha256 >SHA256SUMS)
  echo "$b"
}

install() {  # runs install.sh in bundle $1 with args; output in $work/out, docker calls in $work/log
  local b=$1; shift
  : >"$work/log"
  DOCKER_LOG="$work/log" "$b/install.sh" "$@" >"$work/out" 2>&1
}

# a fresh install loads every image and creates the config, the packs and .env
b=$(new_bundle)
install "$b" || fail "fresh install: $(cat "$work/out")"
{ grep -qx "load -i images/app.tar" "$work/log" && grep -qx "load -i images/postgres.tar" "$work/log"; } \
  || fail "fresh install: images not loaded: $(cat "$work/log")"
cmp -s "$b/config/corelata.yaml" "$b/config/corelata.example.yaml" || fail "config not created"
file_sink "$b/config/corelata.yaml" || fail "the new config does not set audit: { sink: file }"
cmp -s "$b/config/packs/icd203-base/pack.yaml" "$b/config/packs.example/icd203-base/pack.yaml" \
  || fail "config/packs/icd203-base/pack.yaml not created"
grep -Eq '^CORELATA_DB_PASSWORD=[0-9a-f]{48}$' "$b/.env" || fail ".env has no 48-hex password"
[ "$(stat -c %a "$b/.env" 2>/dev/null || stat -f %Lp "$b/.env")" = 600 ] || fail ".env must be mode 600"
{ grep -q "config/corelata.yaml" "$work/out" && grep -q "docker compose up -d --wait" "$work/out"; } \
  || fail "the next steps are not printed"
grep -q "docker compose up -d --wait --force-recreate migrate api worker" "$work/out" \
  || fail "how to apply a config change is not printed"
# CRL-3: wheels/ is inventory; the package is inside images/app.tar
if grep -n wheels "$deploy/install.sh"; then fail "install.sh names wheels/ (CRL-3: inventory only)"; fi
if grep -q wheels "$work/log"; then fail "fresh install: install.sh used wheels/: $(cat "$work/log")"; fi
echo "ok - a fresh install"

# a second run keeps the config, the edited pack and .env; none of them is checked against
# SHA256SUMS (an upgrade copies a new bundle over the install, then runs install.sh)
echo "# edited" >>"$b/config/corelata.yaml"
echo "# tuned" >>"$b/config/packs/icd203-base/pack.yaml"
cp "$b/config/corelata.yaml" "$work/config.before"
cp "$b/config/packs/icd203-base/pack.yaml" "$work/pack.before"
cp "$b/.env" "$work/env.before"
install "$b" || fail "second run: $(cat "$work/out")"
cmp -s "$b/config/corelata.yaml" "$work/config.before" || fail "second run changed the config"
cmp -s "$b/config/packs/icd203-base/pack.yaml" "$work/pack.before" || fail "second run changed the pack"
cmp -s "$b/.env" "$work/env.before" || fail "second run changed .env"
echo "ok - a second run keeps the config, the packs and .env"

# a damaged or incomplete bundle is refused before anything is loaded
b=$(new_bundle)
echo x >>"$b/images/postgres.tar"
if install "$b"; then fail "a damaged bundle was installed"; fi
grep -q "^error: the bundle is damaged or incomplete (.*images/postgres.tar" "$work/out" \
  || fail "damaged: $(cat "$work/out")"
if grep -q "^load" "$work/log"; then fail "damaged: an image was loaded"; fi
[ ! -e "$b/.env" ] || fail "damaged: .env was created"
echo "ok - a damaged bundle is refused"

b=$(new_bundle)
echo x >>"$b/wheels/bonham_keel-0.0.0-py3-none-any.whl"
if install "$b"; then fail "a bundle with a damaged wheel was installed"; fi
grep -q "^error: the bundle is damaged or incomplete (.*wheels/bonham_keel-0.0.0-py3-none-any.whl" "$work/out" \
  || fail "damaged wheel: $(cat "$work/out")"
if grep -q "^load" "$work/log"; then fail "damaged wheel: an image was loaded"; fi
echo "ok - a damaged wheel is refused"

b=$(new_bundle)
rm "$b/images/app.tar"
if install "$b"; then fail "an incomplete bundle was installed"; fi
grep -q "^error: the bundle is damaged or incomplete (.*images/app.tar" "$work/out" \
  || fail "incomplete: $(cat "$work/out")"
if grep -q "^load" "$work/log"; then fail "incomplete: an image was loaded"; fi
[ ! -e "$b/.env" ] || fail "incomplete: .env was created"
echo "ok - an incomplete bundle is refused"

b=$(new_bundle)
rm "$b/SHA256SUMS"
if install "$b"; then fail "a bundle without SHA256SUMS was installed"; fi
grep -q "^error: SHA256SUMS is missing" "$work/out" || fail "no SHA256SUMS: $(cat "$work/out")"
if grep -q "^load" "$work/log"; then fail "no SHA256SUMS: an image was loaded"; fi
[ ! -e "$b/.env" ] || fail "no SHA256SUMS: .env was created"
echo "ok - a bundle without checksums is refused"

b=$(new_bundle)
if STUB_COMPOSE_VERSION=2.20.3 install "$b"; then fail "an old Compose was accepted"; fi
grep -q "^error: Docker Compose 2.20.3 is too old; Corelata needs 2.24.0 or newer" "$work/out" \
  || fail "old compose: $(cat "$work/out")"
STUB_COMPOSE_VERSION=v5.1.3 install "$b" || fail "Compose v5.1.3 was refused: $(cat "$work/out")"
echo "ok - the Compose version is checked"

# an interrupted install (config, no .env) is completed without touching the config
b=$(new_bundle)
cp "$b/config/corelata.example.yaml" "$b/config/corelata.yaml"
echo "# mine" >>"$b/config/corelata.yaml"
cp "$b/config/corelata.yaml" "$work/config.before"
install "$b" || fail "interrupted: $(cat "$work/out")"
cmp -s "$b/config/corelata.yaml" "$work/config.before" || fail "interrupted: config changed"
grep -Eq '^CORELATA_DB_PASSWORD=[0-9a-f]{48}$' "$b/.env" || fail "interrupted: no .env"
echo "ok - an interrupted install keeps the config and creates .env"

# a hardened host's umask 077 must not leave the config unreadable by the containers' uid 10001
b=$(new_bundle)
(umask 077 && install "$b") || fail "umask 077: $(cat "$work/out")"
[ "$(find "$b/config" ! -perm -o=r)" = "" ] || fail "umask 077: a file under config/ is not world-readable"
[ "$(find "$b/config" -type d ! -perm -o=x)" = "" ] || fail "umask 077: a directory under config/ is not world-searchable"
[ -f "$b/config/packs/icd203-base/pack.yaml" ] || fail "umask 077: the pack was not copied"
[ "$(stat -c %a "$b/.env" 2>/dev/null || stat -f %Lp "$b/.env")" = 600 ] || fail "umask 077: .env must stay mode 600"
echo "ok - under umask 077 the config stays readable by the containers"

# a TLS client key in config/ keeps its mode, on a first run and on every later one (CRL-300)
b=$(new_bundle)
add_tls "$b"
(umask 077 && install "$b") || fail "a TLS key, first run: $(cat "$work/out")"
check_tls "$b" "a TLS key, first run"
install "$b" || fail "a TLS key, second run: $(cat "$work/out")"
check_tls "$b" "a TLS key, second run"
b=$(new_bundle)
install "$b" || fail "no TLS key: $(cat "$work/out")"
if grep -q "Not readable by every user" "$work/out"; then fail "no TLS key: something is listed as left alone: $(cat "$work/out")"; fi
if grep -q "private keys" "$work/out"; then fail "no TLS key: a warning about open keys: $(cat "$work/out")"; fi
# a key an earlier install.sh opened: named, not changed
mkdir -p "$b/config/tls" "$b/config/packs/site"
for f in old.key tls/old.key packs/site/old.key; do
  printf -- '-----BEGIN %s KEY-----\nnot a real key\n' PRIVATE >"$b/config/$f"
  chmod 644 "$b/config/$f"
done
install "$b" || fail "an open key: $(cat "$work/out")"
grep -q "^warning: the mode of these private keys lets every user of this host read them:" "$work/out" || fail "an open key: no warning: $(cat "$work/out")"
for f in old.key tls/old.key packs/site/old.key; do
  grep -qx "  config/$f" "$work/out" || fail "an open key: config/$f is not named: $(cat "$work/out")"
  [ "$(mode_of "$b/config/$f")" = 644 ] || fail "an open key: install.sh changed the mode of config/$f"
done
# a closed directory inside an open one is named too: the containers may need it
b=$(new_bundle)
mkdir -p "$b/config/prompts/writer" && chmod 755 "$b/config/prompts" && chmod 750 "$b/config/prompts/writer"
install "$b" || fail "a closed prompts directory: $(cat "$work/out")"
grep -qx "  config/prompts/writer" "$work/out" || fail "a closed prompts directory is not named: $(cat "$work/out")"
[ "$(mode_of "$b/config/prompts/writer")" = 750 ] || fail "install.sh changed a prompts directory"
# a config install.sh cannot open stops it, naming the file; one that is already open does not
b=$(new_bundle)
printf 'x: 1\n' >"$b/config/corelata.yaml"
mkdir -p "$work/nochmod"
# shellcheck disable=SC2016  # $2 is the fake chmod's own argument
printf '#!/bin/sh\necho "chmod: $2: Operation not permitted" >&2\nexit 1\n' >"$work/nochmod/chmod"
chmod 755 "$work/nochmod/chmod"
chmod 600 "$b/config/corelata.yaml"
if PATH="$work/nochmod:$PATH" install "$b"; then fail "a config it cannot open was accepted"; fi
grep -q "chmod: config/corelata.yaml: Operation not permitted" "$work/out" || fail "the closed config is not named: $(cat "$work/out")"
grep -q "^error: cannot make the files above readable for the containers" "$work/out" || fail "a config it cannot open: $(cat "$work/out")"
[ ! -f "$b/.env" ] || fail "a config it cannot open: .env was created"
echo "ok - install.sh never opens a TLS client key"

b=$(new_bundle)
(cd / && "$b/install.sh" --help) >"$work/out" 2>&1 || fail "--help failed: $(cat "$work/out")"
grep -q "Usage: ./install.sh" "$work/out" || fail "--help text: $(cat "$work/out")"
echo "ok - --help works from any directory"

b=$(new_bundle)
if install "$b" --bogus; then fail "an unknown option was accepted"; fi
grep -q "^error: unknown option --bogus" "$work/out" || fail "usage: $(cat "$work/out")"
echo "ok - unknown options are refused"

# --- Podman (CRL-215) ---------------------------------------------------------------------
# Stubs for podman, systemctl and loginctl record their calls in the same log, prefixed with
# their name; they come first on PATH only in these cases. The units go to a temporary
# XDG_CONFIG_HOME, and CORELATA_PODMAN_SCOPE=user makes the run rootless whoever runs the test.
# CORELATA_SYSTEM_UNIT_DIR and CORELATA_HOMES point the other scope's units at empty directories,
# so the host's own Corelata units (if any) never count.
mkdir -p "$work/pbin" "$work/shim" "$work/sysunits" "$work/homes"
export CORELATA_SYSTEM_UNIT_DIR="$work/sysunits" CORELATA_HOMES="$work/homes"
cat >"$work/pbin/podman" <<'EOF'
#!/usr/bin/env bash
echo "podman $*" >>"$DOCKER_LOG"
case $1 in
  --version) echo "podman version ${STUB_PODMAN_VERSION:-4.9.3}" ;;
  info)
    case $* in
      *NetworkBackendInfo.DNS.Path*) echo "${STUB_PODMAN_DNS-/usr/libexec/podman/aardvark-dns}" ;;
      *NetworkBackend*) echo "${STUB_PODMAN_BACKEND:-netavark}" ;;
    esac ;;
  unshare) printf '%s\n' "0 1000 1" "1 ${STUB_SUBUID_START:-100000} ${STUB_SUBUID_COUNT:-65536}" ;;
esac
EOF
cat >"$work/pbin/systemctl" <<'EOF'
#!/usr/bin/env bash
echo "systemctl $*" >>"$DOCKER_LOG"
exit "${STUB_SYSTEMCTL_RC:-0}"
EOF
cat >"$work/pbin/loginctl" <<'EOF'
#!/usr/bin/env bash
echo "loginctl $*" >>"$DOCKER_LOG"
echo "Linger=${STUB_LINGER:-yes}"
EOF
cat >"$work/shim/docker" <<'EOF'
#!/usr/bin/env bash
# podman-docker: `docker` runs podman, and its Compose may even answer
echo "docker $*" >>"$DOCKER_LOG"
case "$1 ${2:-}" in
  "--version ") echo "podman version 4.9.3" ;;
  "compose version") echo "2.29.1" ;;
esac
EOF
chmod +x "$work/pbin/"* "$work/shim/docker"

new_podman_bundle() {  # new_bundle, plus what bundle.sh ships for Podman
  local b
  b=$(new_bundle)
  cp "$deploy/engine.sh" "$b/"
  cp -R "$deploy/podman" "$b/podman"
  # shellcheck disable=SC2094  # find skips SHA256SUMS, so it is not read while written
  (cd "$b" && find . -type f ! -name SHA256SUMS -print0 | sort -z | xargs -0 sha256 >SHA256SUMS)
  echo "$b"
}

xdg=""
pinstall() {  # install.sh in bundle $1, rootless, units under $xdg; like install()
  local b=$1; shift
  : >"$work/log"
  PATH="$work/pbin:$PATH" XDG_CONFIG_HOME="$xdg" CORELATA_PODMAN_SCOPE=${CORELATA_PODMAN_SCOPE:-user} \
    DOCKER_LOG="$work/log" "$b/install.sh" "$@" >"$work/out" 2>&1
}
units_of() { echo "$xdg/containers/systemd"; }

quadlet=""
for q in /usr/libexec/podman/quadlet /usr/lib/systemd/system-generators/podman-system-generator; do
  if [ -x "$q" ]; then quadlet=$q; break; fi
done

xdg=$(mktemp -d "$work/xdg-XXXXXX")
b=$(new_podman_bundle)
CORELATA_ENGINE=podman pinstall "$b" || fail "podman install: $(cat "$work/out")"
[ "$(cat "$b/.engine")" = podman ] || fail "podman install: .engine is $(cat "$b/.engine")"
{ grep -qx "podman load -i images/app.tar" "$work/log" && grep -qx "podman load -i images/postgres.tar" "$work/log"; } \
  || fail "podman install: images not loaded with podman load: $(cat "$work/log")"
if grep -q "^load" "$work/log"; then fail "podman install: docker loaded an image: $(cat "$work/log")"; fi
grep -Eq '^CORELATA_DB_PASSWORD=[0-9a-f]{48}$' "$b/.env" || fail "podman install: .env has no 48-hex password"
grep -q 'base_url: http://host.containers.internal:8000/v1' "$b/config/corelata.yaml" \
  || fail "podman install: the new config does not name host.containers.internal: $(grep base_url "$b/config/corelata.yaml")"
if grep -q 'base_url: http://host.docker.internal' "$b/config/corelata.yaml"; then fail "podman install: host.docker.internal left in the config"; fi
file_sink "$b/config/corelata.yaml" || fail "podman install: the new config does not set audit: { sink: file }"
units=$(units_of)
for f in "$deploy"/podman/*; do
  u="$units/$(basename "$f")"
  [ -f "$u" ] || fail "podman install: $(basename "$f") was not rendered into $units"
  if grep -q '@[A-Z_]*@' "$u"; then fail "podman install: a placeholder is left in $u: $(grep '@[A-Z_]*@' "$u")"; fi
done
grep -qx "EnvironmentFile=$b/.env" "$units/corelata-api.container" || fail "podman install: api does not read $b/.env"
grep -qx "EnvironmentFile=$b/podman.env" "$units/corelata-worker.container" || fail "podman install: worker does not read podman.env"
grep -qx "Volume=$b/config:/etc/corelata:ro,z" "$units/corelata-migrate.container" || fail "podman install: config mount"
grep -qx "Image=docker.io/corelata/app:0.0.0-test" "$units/corelata-api.container" || fail "podman install: app image"
grep -qx "PublishPort=0.0.0.0:8080:8080" "$units/corelata-api.container" || fail "podman install: default port"
grep -qx "WantedBy=default.target" "$units/corelata-postgres.container" || fail "podman install: a rootless unit is not wanted by default.target"
[ "$(mode_of "$b/podman.env")" = 600 ] || fail "podman.env must be mode 600"
password=$(sed -n 's/^CORELATA_DB_PASSWORD=//p' "$b/.env")
for line in POSTGRES_USER=corelata POSTGRES_DB=corelata "POSTGRES_PASSWORD=$password" \
  "CORELATA_DATABASE_URL=postgresql://corelata:$password@postgres:5432/corelata"; do
  grep -qxF "$line" "$b/podman.env" || fail "podman.env lacks ${line%%=*}: $(cat "$b/podman.env")"
done
grep -qx "systemctl --user daemon-reload" "$work/log" || fail "podman install: no systemctl --user daemon-reload: $(cat "$work/log")"
grep -qx "loginctl show-user -p Linger $(id -un)" "$work/log" || fail "podman install: linger not checked"
grep -q "systemctl --user restart corelata-postgres corelata-migrate corelata-api corelata-worker" "$work/out" \
  || fail "podman install: the Podman next steps are not printed: $(cat "$work/out")"
grep -q "podman exec corelata-api corelata doctor" "$work/out" || fail "podman install: doctor step not printed"
[ "$(cat "$b/.podman-scope")" = "user:$(id -u)" ] || fail "podman install: .podman-scope is '$(cat "$b/.podman-scope")', not user:$(id -u)"
if grep -q "docker compose" "$work/out"; then fail "podman install: Docker next steps printed: $(cat "$work/out")"; fi
echo "ok - a Podman install loads with podman load, writes .engine, podman.env and the units"

if [ -n "$quadlet" ]; then
  QUADLET_UNIT_DIRS=$units "$quadlet" -dryrun -user >"$work/quadlet.out" 2>&1 \
    || fail "quadlet rejects the rendered units: $(cat "$work/quadlet.out")"
  for unit in corelata-postgres corelata-migrate corelata-worker corelata-api corelata-network; do
    grep -q "^---$unit.service---$" "$work/quadlet.out" || fail "quadlet generated no $unit.service: $(cat "$work/quadlet.out")"
  done
  grep -q -- "--stop-timeout 300" "$work/quadlet.out" || fail "quadlet: the worker lost its stop timeout"
  echo "ok - $quadlet -dryrun accepts the rendered units"
else
  echo "skip - no Podman Quadlet generator on this host; the rendered units were not validated"
fi

# a second run keeps config, packs and .env, and stays on Podman (even though Docker Compose
# answers); .env changes reach podman.env and the units
cp "$b/.env" "$work/env.before"
cp "$b/config/corelata.yaml" "$work/config.before"
add_tls "$b" # a TLS client key keeps its mode on Podman too (CRL-300)
pinstall "$b" || fail "podman second run: $(cat "$work/out")"
check_tls "$b" "podman second run"
[ "$(cat "$b/.engine")" = podman ] || fail "a second run left Podman"
cmp -s "$b/.env" "$work/env.before" || fail "podman second run changed .env"
cmp -s "$b/config/corelata.yaml" "$work/config.before" || fail "podman second run changed the config"
echo "ok - a second run stays on Podman"

# --units-only: re-derives podman.env and re-renders from .env, without the checksums or images
printf '%s\n' "CORELATA_DB_PASSWORD=\"changed\"" CORELATA_HTTP_BIND=127.0.0.1 CORELATA_HTTP_PORT=9090 >>"$b/.env"
echo x >>"$b/images/app.tar"
pinstall "$b" --units-only || fail "--units-only: $(cat "$work/out")"
grep -qx "PublishPort=127.0.0.1:9090:8080" "$units/corelata-api.container" || fail "--units-only did not follow .env's address and port"
grep -qx "POSTGRES_PASSWORD=changed" "$b/podman.env" || fail "--units-only did not follow .env's password: $(cat "$b/podman.env")"
grep -qx "CORELATA_DATABASE_URL=postgresql://corelata:changed@postgres:5432/corelata" "$b/podman.env" || fail "--units-only: database url"
[ "$(mode_of "$b/podman.env")" = 600 ] || fail "--units-only: podman.env must stay mode 600"
if grep -q "^podman load" "$work/log"; then fail "--units-only loaded images: $(cat "$work/log")"; fi
grep -qx "systemctl --user daemon-reload" "$work/log" || fail "--units-only: no daemon-reload"
printf '%s\n' CORELATA_HTTP_BIND=::1 >>"$b/.env"
pinstall "$b" --units-only || fail "--units-only, IPv6: $(cat "$work/out")"
grep -qx "PublishPort=\[::1\]:9090:8080" "$units/corelata-api.container" \
  || fail "a bare IPv6 bind address is not bracketed for Quadlet: $(grep PublishPort "$units/corelata-api.container")"
grep -q "systemctl --user restart corelata-migrate corelata-api corelata-worker" "$work/out" || fail "--units-only: how to apply it is not printed"
echo "ok - --units-only follows .env without checking the bundle"

mv "$b/.env" "$work/env.kept"
if pinstall "$b" --units-only; then fail "--units-only without .env was accepted"; fi
grep -q "^error: .env is missing" "$work/out" || fail "--units-only without .env: $(cat "$work/out")"
[ ! -e "$b/.env" ] || fail "--units-only created .env"
echo "ok - --units-only refuses a missing .env and creates no password"

# an upgrade: a second bundle directory stops the first one's units and takes them over
old=$b
b=$(new_podman_bundle)
cp "$work/env.kept" "$b/.env"
pinstall "$b" || fail "upgrade: $(cat "$work/out")"
grep -q "Corelata's units run the install in $old" "$work/out" || fail "upgrade: the old directory is not named: $(cat "$work/out")"
grep -qx "systemctl --user stop corelata-api corelata-worker corelata-migrate corelata-postgres" "$work/log" \
  || fail "upgrade: the old units were not stopped: $(cat "$work/log")"
grep -qx "EnvironmentFile=$b/.env" "$units/corelata-api.container" || fail "upgrade: the units still point at the old directory"
pinstall "$b" || fail "upgrade, second run: $(cat "$work/out")"
if grep -q "stop" "$work/log"; then fail "a run in the same directory stopped the units: $(cat "$work/log")"; fi
echo "ok - an upgrade stops the old directory's units and renders the new one's"

# Podman's docker shim is not Docker
xdg=$(mktemp -d "$work/xdg-XXXXXX")
b=$(new_podman_bundle)
: >"$work/log"
PATH="$work/shim:$work/pbin:$PATH" XDG_CONFIG_HOME="$xdg" CORELATA_PODMAN_SCOPE=user DOCKER_LOG="$work/log" \
  "$b/install.sh" >"$work/out" 2>&1 || fail "docker shim: $(cat "$work/out")"
[ "$(cat "$b/.engine")" = podman ] || fail "the podman-docker shim was taken for Docker"
grep -qx "podman load -i images/app.tar" "$work/log" || fail "docker shim: not loaded with podman"
echo "ok - the podman-docker shim means Podman"

xdg=$(mktemp -d "$work/xdg-XXXXXX")
b=$(new_podman_bundle)
CORELATA_ENGINE=docker pinstall "$b" || fail "CORELATA_ENGINE=docker: $(cat "$work/out")"
[ "$(cat "$b/.engine")" = docker ] || fail "CORELATA_ENGINE=docker: .engine is $(cat "$b/.engine")"
[ ! -e "$b/podman.env" ] || fail "a Docker install wrote podman.env"
[ ! -d "$(units_of)" ] || fail "a Docker install rendered units"
grep -q "docker compose up -d --wait" "$work/out" || fail "a Docker install printed no Docker next steps"
if pinstall "$b" --units-only; then fail "--units-only on a Docker install was accepted"; fi
grep -q "^error: --units-only is for an install on Podman" "$work/out" || fail "--units-only on Docker: $(cat "$work/out")"
if CORELATA_ENGINE=lxc pinstall "$b"; then fail "CORELATA_ENGINE=lxc was accepted"; fi
grep -q "^error: CORELATA_ENGINE must be docker or podman" "$work/out" || fail "CORELATA_ENGINE=lxc: $(cat "$work/out")"
echo "ok - CORELATA_ENGINE picks the engine; --units-only is for Podman"

# .engine decides a re-run: an install never moves to the other engine's empty volumes, even
# when Docker loses Compose, and a CORELATA_ENGINE that differs from it stops before anything is
# loaded or written
mkdir -p "$work/nocompose"
cat >"$work/nocompose/docker" <<'EOF'
#!/usr/bin/env bash
# Docker without the Compose plugin; STUB_DOCKER_VOLUMES lists the volumes it holds
echo "docker $*" >>"$DOCKER_LOG"
case "$1 ${2:-}" in
  "compose version") exit 1 ;;
  "volume inspect") case " ${STUB_DOCKER_VOLUMES:-} " in *" $3 "*) echo "[{}]" ;; *) exit 1 ;; esac ;;
esac
EOF
chmod +x "$work/nocompose/docker"
nocompose_install() {  # install.sh in bundle $1, Docker without Compose, Podman installed
  local b=$1; shift
  : >"$work/log"
  PATH="$work/nocompose:$work/pbin:$PATH" XDG_CONFIG_HOME="$xdg" CORELATA_PODMAN_SCOPE=user \
    DOCKER_LOG="$work/log" "$b/install.sh" "$@" >"$work/out" 2>&1
}
engine_kept() {  # engine_kept WHAT EXPECTED-ERROR-START [VAR=VALUE...]: refused, nothing loaded or written
  local what=$1 expected=$2 before
  shift 2
  before=$(cat "$b/.engine")
  if (for kv in "$@"; do export "${kv?}"; done && nocompose_install "$b"); then fail "$what was accepted"; fi
  grep -q "^error: $expected" "$work/out" || fail "$what: $(cat "$work/out")"
  if grep -Eq "^(podman )?load" "$work/log"; then fail "$what: an image was loaded: $(cat "$work/log")"; fi
  [ "$(cat "$b/.engine")" = "$before" ] || fail "$what: .engine changed to $(cat "$b/.engine")"
  [ ! -e "$b/podman.env" ] || fail "$what: podman.env was written"
  [ ! -d "$(units_of)" ] || fail "$what: units were rendered"
}
xdg=$(mktemp -d "$work/xdg-XXXXXX")
b=$(new_podman_bundle)
CORELATA_ENGINE=docker pinstall "$b" || fail ".engine: the Docker install: $(cat "$work/out")"
engine_kept "a Docker install re-run without Compose" "the Docker Compose plugin is missing"
engine_kept "CORELATA_ENGINE=podman over .engine docker" "this install runs on docker (.engine).*CORELATA_ENGINE=podman" CORELATA_ENGINE=podman
grep -q "back up with ./backup.sh" "$work/out" || fail "a refused engine switch does not say how to move: $(cat "$work/out")"
echo podman >"$b/.engine"
engine_kept "CORELATA_ENGINE=docker over .engine podman" "this install runs on podman (.engine)" CORELATA_ENGINE=docker
echo lxc >"$b/.engine"
engine_kept "an unknown .engine" ".engine says 'lxc'"
if CORELATA_ENGINE=podman nocompose_install "$b" --units-only; then fail "--units-only with an unknown .engine was accepted"; fi
grep -q "^error: .engine says 'lxc'" "$work/out" || fail "--units-only, unknown .engine: $(cat "$work/out")"
echo docker >"$b/.engine"
if CORELATA_ENGINE=podman nocompose_install "$b" --units-only; then fail "--units-only moved a Docker install to Podman"; fi
grep -q "^error: this install runs on docker (.engine)" "$work/out" || fail "--units-only over .engine docker: $(cat "$work/out")"
[ ! -e "$b/podman.env" ] || fail "--units-only over .engine docker wrote podman.env"
# a new directory (an upgrade) on a Docker host that lost Compose: Docker's volume means Docker
b=$(new_podman_bundle)
if STUB_DOCKER_VOLUMES=corelata_pgdata nocompose_install "$b"; then fail "a new directory beside Docker's data went on without Compose"; fi
grep -q "^error: the Docker Compose plugin is missing" "$work/out" || fail "Docker's volume: $(cat "$work/out")"
if grep -q "^podman load" "$work/log"; then fail "a new directory beside Docker's data loaded into Podman"; fi
nocompose_install "$b" || fail "no Compose, no Docker volume: $(cat "$work/out")"
[ "$(cat "$b/.engine")" = podman ] || fail "Docker without Compose or Corelata's data did not choose Podman"
echo "ok - .engine keeps a re-run on its engine; a different CORELATA_ENGINE stops; Docker's volume means Docker"

# Podman's requirements are checked before an image is loaded
podman_refused() {  # podman_refused WHAT EXPECTED-ERROR-START [VAR=VALUE...]
  local what=$1 expected=$2
  shift 2
  xdg=$(mktemp -d "$work/xdg-XXXXXX")
  b=$(new_podman_bundle)
  if (for kv in "$@"; do export "${kv?}"; done && CORELATA_ENGINE=podman pinstall "$b"); then
    fail "$what was accepted"
  fi
  grep -q "^error: $expected" "$work/out" || fail "$what: $(cat "$work/out")"
  if grep -q "^podman load" "$work/log"; then fail "$what: an image was loaded"; fi
  [ ! -e "$b/.env" ] || fail "$what: .env was created"
}
podman_refused "Podman 4.6" "Podman 4.6.1 is too old; Corelata needs 4.9.0 or newer" STUB_PODMAN_VERSION=4.6.1
podman_refused "the CNI backend" "Podman's network backend is 'cni'" STUB_PODMAN_BACKEND=cni
podman_refused "no aardvark-dns" "aardvark-dns is missing" STUB_PODMAN_DNS=
podman_refused "no linger" "lingering is off for $(id -un).*sudo loginctl enable-linger $(id -un)" STUB_LINGER=no
podman_refused "too few subuids" "the subordinate uids of $(id -un) do not reach uid 10001.*usermod --add-subuids" STUB_SUBUID_COUNT=10000
echo "ok - Podman's version, netavark, aardvark-dns, linger and subuids are checked first"

# a rootful install: system units, wanted by multi-user.target, no linger or subuid check
xdg=$(mktemp -d "$work/xdg-XXXXXX")
b=$(new_podman_bundle)
: >"$work/log"
PATH="$work/pbin:$PATH" CORELATA_ENGINE=podman CORELATA_PODMAN_SCOPE=system CORELATA_UNIT_DIR="$xdg/system" \
  STUB_LINGER=no STUB_SUBUID_COUNT=1 DOCKER_LOG="$work/log" "$b/install.sh" >"$work/out" 2>&1 \
  || fail "rootful: $(cat "$work/out")"
grep -qx "WantedBy=multi-user.target" "$xdg/system/corelata-api.container" || fail "rootful: not wanted by multi-user.target"
grep -qx "systemctl daemon-reload" "$work/log" || fail "rootful: no system daemon-reload: $(cat "$work/log")"
if grep -q -- "--user" "$work/log"; then fail "rootful: a --user call: $(cat "$work/log")"; fi
grep -q "^  2. systemctl restart corelata-postgres" "$work/out" || fail "rootful: next steps: $(cat "$work/out")"
[ "$(cat "$b/.podman-scope")" = system ] || fail "rootful: .podman-scope is '$(cat "$b/.podman-scope")', not system"
echo "ok - a rootful install writes system units"

# .podman-scope keeps a re-run in its scope: sudo on a rootless install, a rootless run on a root
# install, or another user stops before anything is loaded or written (CRL-215)
scope_refused() {  # scope_refused WHAT EXPECTED-ERROR-START [ARG...]: install.sh in $b, rootless
  local what=$1 expected=$2 before
  shift 2
  before=$(cat "$b/.podman-scope")
  rm -f "$b/podman.env"
  if pinstall "$b" "$@"; then fail "$what was accepted"; fi
  grep -q "^error: $expected" "$work/out" || fail "$what: $(cat "$work/out")"
  if grep -Eq "^podman load|daemon-reload" "$work/log"; then fail "$what: loaded or rendered: $(cat "$work/log")"; fi
  [ ! -e "$b/podman.env" ] || fail "$what: podman.env was written"
  [ "$(cat "$b/.podman-scope")" = "$before" ] || fail "$what: .podman-scope changed to $(cat "$b/.podman-scope")"
}
scope_refused "a rootless run on a root install" "this install runs as root (system units) (.podman-scope).*run it as root (sudo)"
scope_refused "--units-only, rootless, on a root install" "this install runs as root" --units-only
echo "user:4242424" >"$b/.podman-scope"
scope_refused "another user's install" "this install runs as the user with uid 4242424 (uid 4242424, rootless) (.podman-scope).*log in as that user"
scope_refused "--units-only for another user's install" "this install runs as the user with uid 4242424" --units-only
id -u >"$b/.podman-scope"
scope_refused "a .podman-scope without a scope" ".podman-scope says '$(id -u)'; it must say system or user:<uid>"
echo "user:$(id -u)" >"$b/.podman-scope"
: >"$work/log"
PATH="$work/pbin:$PATH" CORELATA_PODMAN_SCOPE=system CORELATA_UNIT_DIR="$xdg/system" DOCKER_LOG="$work/log" \
  "$b/install.sh" >"$work/out" 2>&1 && fail "sudo on a rootless install was accepted"
grep -q "^error: this install runs as the user .* (uid $(id -u), rootless) (.podman-scope).*not sudo" "$work/out" \
  || fail "sudo on a rootless install: $(cat "$work/out")"
if grep -Eq "^podman load|daemon-reload" "$work/log"; then fail "sudo on a rootless install: loaded or rendered: $(cat "$work/log")"; fi
echo "ok - .podman-scope stops a run as another user, or as root on a rootless install, before anything happens"

# a new directory (an upgrade, or a first install) never starts a second Corelata in the other
# scope: rootless beside root's units, or as root beside a service user's
xdg=$(mktemp -d "$work/xdg-XXXXXX")
b=$(new_podman_bundle)
touch "$work/sysunits/corelata-api.container"
if CORELATA_ENGINE=podman pinstall "$b"; then fail "a rootless install beside root's units was accepted"; fi
grep -q "^error: Corelata already runs as root on this host ($work/sysunits/corelata-api.container)" "$work/out" \
  || fail "rootless beside root's units: $(cat "$work/out")"
if grep -q "^podman load" "$work/log"; then fail "rootless beside root's units: an image was loaded"; fi
[ ! -e "$b/.podman-scope" ] || fail "rootless beside root's units: .podman-scope was written"
rm "$work/sysunits/corelata-api.container"
mkdir -p "$work/homes/svc/.config/containers/systemd"
touch "$work/homes/svc/.config/containers/systemd/corelata-api.container"
: >"$work/log"
PATH="$work/pbin:$PATH" CORELATA_ENGINE=podman CORELATA_PODMAN_SCOPE=system CORELATA_UNIT_DIR="$xdg/system" \
  DOCKER_LOG="$work/log" "$b/install.sh" >"$work/out" 2>&1 && fail "a root install beside a user's units was accepted"
grep -q "^error: Corelata already runs rootless on this host ($work/homes/svc/.config/containers/systemd/corelata-api.container)" "$work/out" \
  || fail "root beside a user's units: $(cat "$work/out")"
if grep -q "^podman load" "$work/log"; then fail "root beside a user's units: an image was loaded"; fi
: >"$work/log"
PATH="$work/pbin:$PATH" CORELATA_ENGINE=podman CORELATA_PODMAN_SCOPE=system CORELATA_UNIT_DIR="$xdg/system" \
  DOCKER_LOG="$work/log" "$b/install.sh" --units-only >"$work/out" 2>&1 && fail "--units-only as root beside a user's units was accepted"
grep -q "^error: Corelata already runs rootless on this host" "$work/out" || fail "--units-only as root beside a user's units: $(cat "$work/out")"
rm -r "$work/homes/svc"
echo "ok - an install stops when Corelata's units exist in the other scope's directory"

# an existing config is never rewritten for Podman
xdg=$(mktemp -d "$work/xdg-XXXXXX")
b=$(new_podman_bundle)
cp "$b/config/corelata.example.yaml" "$b/config/corelata.yaml"
CORELATA_ENGINE=podman pinstall "$b" || fail "existing config: $(cat "$work/out")"
cmp -s "$b/config/corelata.yaml" "$b/config/corelata.example.yaml" || fail "an existing config was changed for Podman"
echo "ok - an existing config is kept as it is under Podman"

echo "install.sh: all tests passed"
