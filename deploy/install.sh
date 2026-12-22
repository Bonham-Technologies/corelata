#!/usr/bin/env bash
# Install or upgrade Corelata from this bundle (operator guide, "Install"). It checks the
# bundle's checksums, loads its images into Docker or Podman, and creates config/corelata.yaml,
# config/packs/ and .env when they do not exist yet; it never overwrites them. On Podman it also
# writes podman.env, .podman-scope and the Quadlet units; --units-only does only that, after a
# change to .env.
# Usage: ./install.sh [--units-only]    (CORELATA_ENGINE=docker or podman picks the engine)
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
self=$here/$(basename "$0")
cd "$here"

MIN_COMPOSE=2.24.0
MIN_PODMAN=4.9.0
die() { echo "error: $*" >&2; exit 1; }
sha256() { if command -v sha256sum >/dev/null; then sha256sum "$@"; else shasum -a 256 "$@"; fi; }

# version_ok MINIMUM VERSION: VERSION is MINIMUM or newer
version_ok() { [ "$(printf '%s\n%s\n' "$1" "$2" | sort -V | head -n1)" = "$1" ]; }

units_only=false
for arg in "$@"; do
  case $arg in
    -h | --help) sed -n '2,7s/^# \{0,1\}//p' "$self"; exit 0 ;;
    --units-only) units_only=true ;;
    *) echo "error: unknown option $arg (usage: ./install.sh [--units-only])" >&2; exit 2 ;;
  esac
done

# --- The engine (CRL-215) ---------------------------------------------------------------------
# CORELATA_ENGINE when set; else the engine .engine recorded at an earlier run in this directory,
# so a re-run never moves an install to the other engine's (empty) volumes, and a CORELATA_ENGINE
# that differs from it stops; else Podman when this host already runs Corelata's Quadlet units;
# else Docker when it has Compose (and is not Podman's docker shim), or when Docker already holds
# Corelata's database volume; else Podman when installed.

quadlet_units_exist() {
  local d dirs=("${XDG_CONFIG_HOME:-${HOME:-/nonexistent}/.config}/containers/systemd" "${CORELATA_SYSTEM_UNIT_DIR:-/etc/containers/systemd}")
  if [ -n "${CORELATA_UNIT_DIR:-}" ]; then dirs=("$CORELATA_UNIT_DIR"); fi
  for d in "${dirs[@]}"; do
    if [ -f "$d/corelata-api.container" ]; then return 0; fi
  done
  return 1
}

real_docker() { command -v docker >/dev/null && ! docker --version 2>/dev/null | grep -qi podman; }

choose_engine() {
  local recorded=""
  if [ -f .engine ]; then
    recorded=$(tr -d '[:space:]' <.engine)
    case $recorded in
      docker | podman) ;;
      *) die ".engine says '$recorded'; it must say docker or podman: write the engine this install runs on into it" ;;
    esac
  fi
  if [ -n "${CORELATA_ENGINE:-}" ]; then
    case $CORELATA_ENGINE in
      docker | podman) ;;
      *) die "CORELATA_ENGINE must be docker or podman, not '$CORELATA_ENGINE'" ;;
    esac
    if [ -n "$recorded" ] && [ "$recorded" != "$CORELATA_ENGINE" ]; then
      die "this install runs on $recorded (.engine), and its data is in $recorded's volumes; CORELATA_ENGINE=$CORELATA_ENGINE would start it on $CORELATA_ENGINE with none of it. To move to $CORELATA_ENGINE, back up with ./backup.sh, install the bundle in a new directory with CORELATA_ENGINE=$CORELATA_ENGINE and restore the backup there (operator guide, \"Install with Podman\")"
    fi
    echo "$CORELATA_ENGINE"
  elif [ -n "$recorded" ]; then
    echo "$recorded"
  elif quadlet_units_exist; then
    echo podman
  elif real_docker && docker compose version >/dev/null 2>&1; then
    echo docker
  elif real_docker && docker volume inspect corelata_pgdata >/dev/null 2>&1; then
    echo docker # Corelata's data is in Docker; the Compose check below says what is missing
  elif command -v podman >/dev/null; then
    echo podman
  elif command -v docker >/dev/null; then
    echo docker # the Compose check below says what is missing
  else
    die "neither Docker nor Podman is installed (operator guide, Requirements)"
  fi
}

# read_env KEY: KEY's last value in .env, without the quotes Compose would remove
read_env() {
  local v
  v=$(sed -n "s/^[[:space:]]*$1[[:space:]]*=//p" .env | tail -n1 | tr -d '\r')
  case $v in
    \"*\") v=${v#\"} v=${v%\"} ;;
    \'*\') v=${v#\'} v=${v%\'} ;;
  esac
  printf '%s' "$v"
}

# subuid_covers UID: rootless Podman maps container uid UID to one of the user's subordinate uids.
# The effective map first (what Podman really uses), then getsubids, then /etc/subuid.
subuid_covers() {
  local map user
  user=$(id -un)
  if map=$(podman unshare cat /proc/self/uid_map 2>/dev/null) && [ -n "$map" ]; then
    awk -v u="$1" '$1 <= u && u < $1 + $3 { found = 1 } END { exit !found }' <<<"$map"
  elif command -v getsubids >/dev/null && map=$(getsubids "$user" 2>/dev/null) && [ -n "$map" ]; then
    awk -v u="$1" '{ total += $NF } END { exit !(u >= 1 && u <= total) }' <<<"$map"
  elif [ -r /etc/subuid ]; then
    awk -F: -v n="$user" -v i="$(id -u)" -v u="$1" '$1 == n || $1 == i { total += $3 }
      END { exit !(u >= 1 && u <= total) }' /etc/subuid
  else
    return 1
  fi
}

# The units read the database password from podman.env, which this derives from .env every run,
# and the bundle's directory, version and HTTP address are written into them, so both are
# rewritten at every run: edit .env or the templates in podman/, never the rendered copies.
podman_units() {
  local password bind port version wanted target old f
  password=$(read_env CORELATA_DB_PASSWORD)
  [ -n "$password" ] || die ".env sets no CORELATA_DB_PASSWORD; copy the .env the database was created with here, then run ./install.sh again"
  bind=$(read_env CORELATA_HTTP_BIND)
  bind=${bind:-0.0.0.0}
  port=$(read_env CORELATA_HTTP_PORT)
  port=${port:-8080}
  version=$(cat VERSION)
  [[ "$here" =~ ^/[A-Za-z0-9._/+-]+$ ]] \
    || die "the install directory $here has characters the units cannot hold; use letters, digits and . _ - + / only"
  [[ "$version" =~ ^[A-Za-z0-9._+-]+$ ]] || die "VERSION holds '$version', not a version"
  [[ "$bind" =~ ^[0-9A-Fa-f.:]+$|^\[[0-9A-Fa-f:]+\]$ ]] || die "CORELATA_HTTP_BIND in .env is '$bind', not an IP address"
  # Docker takes a bare IPv6 address (::1); Quadlet's PublishPort needs it in brackets ([::1])
  if [[ "$bind" == *:* && "$bind" != \[* ]]; then bind="[$bind]"; fi
  if ! [[ "$port" =~ ^[0-9]+$ ]] || [ "$port" -lt 1 ] || [ "$port" -gt 65535 ]; then
    die "CORELATA_HTTP_PORT in .env is '$port', not a port number"
  fi
  (
    umask 077
    printf '%s\n' \
      "# Written by install.sh from .env at every run (CRL-215): edit .env, then ./install.sh --units-only." \
      "POSTGRES_USER=corelata" "POSTGRES_DB=corelata" "POSTGRES_PASSWORD=$password" \
      "CORELATA_DATABASE_URL=postgresql://corelata:$password@postgres:5432/corelata" >podman.env.new
  )
  chmod 600 podman.env.new
  mv podman.env.new podman.env

  if [ "$(podman_scope)" = user ]; then wanted=default.target; else wanted=multi-user.target; fi
  target=$(unit_dir)
  scope_id >.podman-scope # checked by check_scope: the units, volumes and images are this scope's
  mkdir -p "$target" || die "could not create $target"
  # An upgrade unpacks a new directory: the units of the old one stop before they are replaced.
  if [ -f "$target/corelata-api.container" ]; then
    old=$(sed -n 's|^EnvironmentFile=\(.*\)/\.env$|\1|p' "$target/corelata-api.container" | head -n1)
    if [ -n "$old" ] && [ "$old" != "$here" ]; then
      echo "Corelata's units run the install in $old; stopping them to run this one ($here) ..."
      units_ctl stop corelata-api corelata-worker corelata-migrate corelata-postgres \
        || die "could not stop the units of $old; stop them with $(units_ctl_text) stop corelata-api corelata-worker corelata-migrate corelata-postgres, then run ./install.sh again"
    fi
  fi
  for f in "${PODMAN_UNITS[@]}"; do
    sed -e "s|@DIR@|$here|g" -e "s|@VERSION@|$version|g" -e "s|@BIND@|$bind|g" \
      -e "s|@PORT@|$port|g" -e "s|@WANTED_BY@|$wanted|g" "podman/$f" >"$target/$f.new" \
      || die "could not write $target/$f"
    mv "$target/$f.new" "$target/$f"
  done
  units_ctl daemon-reload \
    || die "$(units_ctl_text) daemon-reload failed (see above); a rootless install needs the service user's own systemd: log in as that user, or see \"Failed to connect to bus\" in the operator guide's Troubleshooting"
  echo "Wrote podman.env and the units in $target"
}

if $units_only; then
  engine=$(choose_engine)
  [ "$engine" = podman ] \
    || die "--units-only is for an install on Podman; this one runs on Docker Compose: apply a change with docker compose up -d --wait --force-recreate migrate api worker"
  # shellcheck disable=SC1091  # engine.sh: beside this script, in the bundle and in deploy/
  . ./engine.sh
  check_scope
  check_other_scope
  [ -f .env ] || die ".env is missing, so there is no database password: run ./install.sh first, or on an upgrade copy the old directory's .env here"
  podman_units
  cat <<EOF
Apply it:
  $(units_ctl_text) restart corelata-migrate corelata-api corelata-worker
EOF
  exit 0
fi

# 1. The bundle is complete and undamaged.
[ -f SHA256SUMS ] || die "SHA256SUMS is missing: this is not a complete Corelata bundle; copy it again"
echo "Checking the bundle's checksums ..."
if ! report=$(sha256 -c SHA256SUMS 2>&1); then
  # sha256sum and shasum word a missing or altered file differently; collect the names from both.
  bad=$(printf '%s\n' "$report" | { grep -E 'FAILED|No such file' || true; } \
    | sed -E 's/: FAILED.*//; s/^[a-z0-9]*sum: +//; s/: No such file.*//' | sort -u | head -3 | paste -sd ' ' -)
  die "the bundle is damaged or incomplete (${bad:-checksums do not match}); copy it again and re-run ./install.sh"
fi

# 2. The engine: Docker and a recent enough Compose, or Podman with what its units need.
engine=$(choose_engine)
if [ "$engine" = docker ]; then
  command -v docker >/dev/null || die "docker is not installed (operator guide, Requirements)"
  compose=$(docker compose version --short 2>/dev/null) \
    || die "the Docker Compose plugin is missing; install Docker Compose $MIN_COMPOSE or newer"
  compose=${compose#v}
  if ! version_ok "$MIN_COMPOSE" "$compose"; then
    die "Docker Compose $compose is too old; Corelata needs $MIN_COMPOSE or newer"
  fi
else
  # shellcheck disable=SC1091  # engine.sh: beside this script, in the bundle and in deploy/
  . ./engine.sh
  # the scope this install runs in (.podman-scope) and the other scope's units, before anything loads
  check_scope
  check_other_scope
  command -v podman >/dev/null || die "podman is not installed (operator guide, Requirements)"
  podman_version=$(podman --version 2>/dev/null | awk '{print $NF}')
  podman_version=${podman_version#v}
  [ -n "$podman_version" ] || die "podman --version printed no version; is Podman installed correctly?"
  version_ok "$MIN_PODMAN" "$podman_version" \
    || die "Podman $podman_version is too old; Corelata needs $MIN_PODMAN or newer (operator guide, Requirements)"
  command -v systemctl >/dev/null || die "systemctl is missing: Corelata runs on Podman as Quadlet units, which need systemd"
  backend=$(podman info --format '{{.Host.NetworkBackend}}' 2>/dev/null) || backend=""
  [ "$backend" = netavark ] \
    || die "Podman's network backend is '${backend:-unknown}'; Corelata's containers find each other by name through netavark and aardvark-dns: install both and set network_backend = \"netavark\" in containers.conf (operator guide, Requirements)"
  dns=$(podman info --format '{{.Host.NetworkBackendInfo.DNS.Path}}' 2>/dev/null) || dns=""
  [ -n "$dns" ] || die "aardvark-dns is missing, so the containers cannot find each other by name: install the aardvark-dns package (operator guide, Requirements)"
  if [ "$(podman_scope)" = user ]; then
    user=$(id -un)
    [ "$(loginctl show-user -p Linger "$user" 2>/dev/null)" = Linger=yes ] \
      || die "lingering is off for $user, so Corelata would stop when $user logs out and would not start at boot: run sudo loginctl enable-linger $user, then ./install.sh again"
    subuid_covers 10001 \
      || die "the subordinate uids of $user do not reach uid 10001, the uid the Corelata containers run as: run sudo usermod --add-subuids 100000-165535 --add-subgids 100000-165535 $user, then podman system migrate, then ./install.sh again"
  fi
fi

# 3. The images.
for archive in images/*.tar; do
  echo "Loading $archive ..."
  if [ "$engine" = docker ]; then
    docker load -i "$archive" >/dev/null || die "docker could not load $archive; is the Docker daemon running?"
  else
    podman load -i "$archive" >/dev/null || die "podman could not load $archive; see the message above"
  fi
done

# 4. The config, the packs and the database password: created once, never overwritten.
if [ ! -f config/corelata.yaml ]; then
  if [ "$engine" = podman ]; then # Podman maps the host as host.containers.internal
    sed '/base_url:/s/host\.docker\.internal/host.containers.internal/' config/corelata.example.yaml >config/corelata.yaml
  else
    cp config/corelata.example.yaml config/corelata.yaml
  fi
fi
if [ ! -d config/packs ]; then cp -R config/packs.example config/packs; fi
# The containers run as uid 10001 and read config/ through a bind mount. A hardened host's
# umask (027, 077) applies to the extracted bundle and to the copies above, so open up what holds
# no secret: config/ itself, the YAML files in it (model-server keys live in .env, which stays
# mode 600) and the packs. Anything else in config/ keeps its owner and mode, because it may be a
# TLS client key (backends.<name>.client_key), which only the containers may read (CRL-300).
# Only entries that lack the bits are touched, so files another user owns are no error while open.
open_up() { # open_up MODE FILE...
  local mode=$1
  shift
  chmod "$mode" "$@" || die "cannot make the files above readable for the containers (uid 10001): run \"chmod $mode\" on them as their owner or root, then ./install.sh again"
}
if [ -n "$(find config -prune ! -perm -005)" ]; then open_up a+rx config; fi
while IFS= read -r f; do open_up a+r "$f"; done < <(find config -mindepth 1 -maxdepth 1 -type f \( -name '*.yaml' -o -name '*.yml' \) ! -perm -004)
for packs in config/packs config/packs.example; do
  if [ ! -d "$packs" ] || [ -L "$packs" ]; then continue; fi
  if [ -n "$(find "$packs" \( -type d ! -perm -005 \) -o \( -type f ! -perm -004 \))" ]; then chmod -R a+rX "$packs" || die "cannot make $packs readable for the containers (uid 10001): run \"chmod -R a+rX $packs\" as its owner or root, then ./install.sh again"; fi
done
# Name the rest: closed files the containers may not reach, and keys that are open (install.sh
# opened everything in config/ up to 0.1.9).
closed=$(find config -mindepth 1 ! -type l \( ! -perm -004 -o -type d ! -perm -005 \) -print -prune 2>/dev/null | sort) || true
if [ -n "$closed" ]; then
  echo "Not readable by every user of this host, and left so:"
  printf '%s\n' "$closed" | sed 's/^/  /'
  echo "That is right for a TLS client key. The containers (uid 10001) must be able to read each file corelata.yaml names (operator guide, \"TLS: your own CA and client certificates\")."
fi
open_keys=""
while IFS= read -r f; do
  if grep -q -e '-----BEGIN .*PRIVATE KEY-----' "$f" 2>/dev/null; then open_keys="$open_keys  $f"$'\n'; fi
done < <(find config -type f -perm -004 2>/dev/null | sort)
if [ -n "$open_keys" ]; then
  echo "warning: the mode of these private keys lets every user of this host read them:" >&2
  printf '%s' "$open_keys" >&2
  echo "Give each to the containers' user alone (operator guide, \"TLS: your own CA and client certificates\"), and consider replacing it. An earlier install.sh may have opened it, and this one opens everything in config/packs/: keep no key there." >&2
fi
if [ ! -f .env ]; then
  password=$(od -An -tx1 -N24 /dev/urandom | tr -d ' \n')
  (
    umask 077
    printf '%s\n' \
      "# Created by install.sh. Keep this file: the database was created with this password." \
      "CORELATA_DB_PASSWORD=$password" >.env
  )
fi

echo "$engine" >.engine
if [ "$engine" = podman ]; then
  podman_units
  ctl=$(units_ctl_text)
  port=$(read_env CORELATA_HTTP_PORT)
  port=${port:-8080}
  cat <<EOF

Corelata $(cat VERSION) is installed on Podman. Next:
  1. Edit config/corelata.yaml: your model servers (backends), models and roles.
     Your standards packs live in config/packs (icd203-base to start; tune or replace it).
     A model server on this host is at host.containers.internal.
  2. $ctl restart corelata-postgres corelata-migrate corelata-api corelata-worker
  3. podman exec corelata-api corelata doctor
Then open http://<host>:$port. The operator guide (operator-guide.md) has the details.
To apply a later change to config/:
  $ctl restart corelata-migrate corelata-api corelata-worker
After a change to .env, run ./install.sh --units-only first.
EOF
  exit 0
fi

cat <<EOF

Corelata $(cat VERSION) is installed. Next:
  1. Edit config/corelata.yaml: your model servers (backends), models and roles.
     Your standards packs live in config/packs (icd203-base to start; tune or replace it).
  2. docker compose up -d --wait
  3. docker compose exec api corelata doctor
Then open http://<host>:8080. The operator guide (operator-guide.md) has the details.
To apply a later change to config/ or .env:
  docker compose up -d --wait --force-recreate migrate api worker
EOF
