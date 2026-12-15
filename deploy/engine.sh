# shellcheck shell=bash
# The container engine an install runs on, Docker Compose or Podman with Quadlet units (CRL-215).
# install.sh writes the choice to .engine (one word); backup.sh and restore.sh source this file
# from the install directory and act through the helpers below, so the Docker commands stay
# exactly what they were. A missing .engine means docker: installs from before Podman support.
# The scripts that source it define die() and set engine (docker or podman) for the helpers.
# shellcheck disable=SC2154  # engine: set by the script that sources this file

# shellcheck disable=SC2034  # install.sh renders these
PODMAN_UNITS=(corelata.network corelata-pgdata.volume corelata-files.volume
  corelata-postgres.container corelata-migrate.container corelata-worker.container
  corelata-api.container)

engine_recorded() { # the engine .engine names, or docker
  local recorded=docker
  if [ -f .engine ]; then recorded=$(tr -d '[:space:]' <.engine); fi
  case $recorded in
    docker | podman) echo "$recorded" ;;
    *) die ".engine says '$recorded'; it must say docker or podman (run ./install.sh again)" ;;
  esac
}

# Rootless Podman runs the units in the service user's systemd instance (systemctl --user);
# root runs them in the system's. CORELATA_PODMAN_SCOPE (user or system) overrides the choice
# by user id, for the tests.
podman_scope() {
  case ${CORELATA_PODMAN_SCOPE:-} in
    user | system) echo "$CORELATA_PODMAN_SCOPE" ;;
    "") if [ "$(id -u)" = 0 ]; then echo system; else echo user; fi ;;
    *) die "CORELATA_PODMAN_SCOPE must be user or system, not '$CORELATA_PODMAN_SCOPE'" ;;
  esac
}

# Where Quadlet reads the units: CORELATA_UNIT_DIR when set (the tests), else the scope's own
# directory.
unit_dir() {
  if [ -n "${CORELATA_UNIT_DIR:-}" ]; then
    echo "$CORELATA_UNIT_DIR"
  elif [ "$(podman_scope)" = user ]; then
    echo "${XDG_CONFIG_HOME:-${HOME:?HOME is not set}/.config}/containers/systemd"
  else
    echo "${CORELATA_SYSTEM_UNIT_DIR:-/etc/containers/systemd}"
  fi
}

# --- The scope an install runs in -----------------------------------------------------------------
# A rootless install's units, volumes and images belong to its service user; root's are separate
# and empty. install.sh records the scope beside .engine, in .podman-scope: user:<uid> or system.
# Every later install.sh, backup.sh and restore.sh run on Podman checks it first, so `sudo` on a
# rootless install (or the wrong user) stops instead of starting Corelata on empty volumes.

scope_id() { # this run's scope, as .podman-scope records it
  if [ "$(podman_scope)" = user ]; then echo "user:$(id -u)"; else echo system; fi
}

scope_text() { # scope_text user:<uid>|system: how an operator names that scope
  local uid name
  case $1 in
    system) echo "root (system units)" ;;
    user:*)
      uid=${1#user:}
      name=$(id -un "$uid" 2>/dev/null) || name=""
      echo "the user ${name:-with uid $uid} (uid $uid, rootless)"
      ;;
  esac
}

# check_scope: dies when .podman-scope names another scope than this run's; no file, no check
# (install.sh writes it).
check_scope() {
  local recorded current
  [ -f .podman-scope ] || return 0
  recorded=$(tr -d '[:space:]' <.podman-scope)
  [[ "$recorded" =~ ^(system|user:[0-9]+)$ ]] \
    || die ".podman-scope says '$recorded'; it must say system or user:<uid>, the scope this install runs in"
  current=$(scope_id)
  [ "$recorded" = "$current" ] && return 0
  if [ "$recorded" = system ]; then
    die "this install runs as $(scope_text system) (.podman-scope), and its data is in root's volumes; run it as root (sudo), not as $(scope_text "$current")"
  fi
  die "this install runs as $(scope_text "$recorded") (.podman-scope), and its data is in that user's volumes; as $(scope_text "$current") it would start with none of it: log in as that user (ssh or the console, not sudo or su) and run it there"
}

# other_scope_unit: prints Corelata's API unit in the other scope's directory, if there is one:
# as a user, the system directory; as root, the service users' directories (sudo's user's, and
# every home under /home). CORELATA_SYSTEM_UNIT_DIR and CORELATA_HOMES override both, for the tests.
other_scope_unit() {
  local f h homes=()
  if [ "$(podman_scope)" = user ]; then
    f=${CORELATA_SYSTEM_UNIT_DIR:-/etc/containers/systemd}/corelata-api.container
    if [ -f "$f" ]; then echo "$f"; fi
    return 0
  fi
  if [ -n "${CORELATA_HOMES:-}" ]; then
    homes=("$CORELATA_HOMES"/*)
  else
    if [ -n "${SUDO_USER:-}" ] && h=$(getent passwd "$SUDO_USER" | cut -d: -f6) && [ -n "$h" ]; then homes+=("$h"); fi
    homes+=(/home/*)
  fi
  for h in "${homes[@]}"; do
    f=$h/.config/containers/systemd/corelata-api.container
    if [ -f "$f" ]; then
      echo "$f"
      return 0
    fi
  done
}

# check_other_scope: dies when Corelata's units already exist in the other scope's directory.
check_other_scope() {
  local f
  f=$(other_scope_unit)
  [ -z "$f" ] && return 0
  if [ "$(podman_scope)" = user ]; then
    die "Corelata already runs as root on this host ($f); a second, rootless install would start with none of its data. Run ./install.sh as root (sudo), or remove the system units first (operator guide, Uninstall)"
  fi
  die "Corelata already runs rootless on this host ($f); as root this would start on root's empty volumes. Log in as that service user and run ./install.sh there, not with sudo, or remove that user's units first (operator guide, Uninstall)"
}

units_ctl() { # systemctl in the units' scope
  if [ "$(podman_scope)" = user ]; then systemctl --user "$@"; else systemctl "$@"; fi
}

units_ctl_text() { # the same command, as an operator types it
  if [ "$(podman_scope)" = user ]; then echo "systemctl --user"; else echo systemctl; fi
}

journal_text() {
  if [ "$(podman_scope)" = user ]; then echo "journalctl --user"; else echo journalctl; fi
}

# wait_for SECONDS COMMAND...: runs COMMAND every 2 s until it succeeds; fails after SECONDS
# (CORELATA_WAIT_S, when set, instead: the tests).
wait_for() {
  local deadline=$((SECONDS + ${CORELATA_WAIT_S:-$1}))
  shift
  until "$@" >/dev/null 2>&1; do
    [ "$SECONDS" -lt "$deadline" ] || return 1
    sleep 2
  done
}

db_ready() { podman exec corelata-postgres pg_isready -q -h 127.0.0.1 -U corelata -d corelata; }
api_healthy() { podman healthcheck run corelata-api; }

# --- What backup.sh and restore.sh do, by engine ------------------------------------------------

db_exec() { # a command in the database container, reading this script's stdin
  if [ "$engine" = docker ]; then
    docker compose exec -T postgres "$@"
  else
    podman exec -i corelata-postgres "$@"
  fi
}

# files_run ENTRYPOINT ARG...: a one-shot app container with the files volume at /data/files,
# reading this script's stdin
files_run() {
  local entrypoint=$1
  shift
  if [ "$engine" = docker ]; then
    docker compose run --rm --no-deps -T --entrypoint "$entrypoint" worker "$@"
  else
    podman run --rm -i --pull never --network none -v corelata_files:/data/files \
      --entrypoint "$entrypoint" "docker.io/corelata/app:$(cat VERSION)" "$@"
  fi
}

stop_app() { # api and worker; on Podman migrate too, so start_all runs it again
  if [ "$engine" = docker ]; then
    docker compose stop api worker
  else
    units_ctl stop corelata-api corelata-worker corelata-migrate
  fi
}

# start_all [--wait]: the whole stack; migrations run first. With --wait, until the API is
# healthy (Podman: at most 300 s).
start_all() {
  if [ "$engine" = docker ]; then
    docker compose up -d "$@"
    return
  fi
  if ! { units_ctl start corelata-postgres && units_ctl restart corelata-migrate \
    && units_ctl start corelata-api corelata-worker; }; then
    return 1
  fi
  if [ "${1:-}" = --wait ]; then wait_for 300 api_healthy; fi
}

start_db() { # the database alone, until it accepts connections (Podman: at most 300 s)
  if [ "$engine" = docker ]; then
    docker compose up -d --wait postgres
  else
    units_ctl start corelata-postgres && wait_for 300 db_ready
  fi
}

status_text() { # how an operator sees whether the stack runs
  if [ "$engine" = docker ]; then
    echo "docker compose ps"
  else
    echo "$(units_ctl_text) status corelata-postgres corelata-api corelata-worker"
  fi
}

start_text() { # how an operator starts the stack by hand
  if [ "$engine" = docker ]; then
    echo "docker compose up -d"
  else
    echo "$(units_ctl_text) restart corelata-migrate, then $(units_ctl_text) start corelata-api corelata-worker"
  fi
}

logs_text() { # where an operator reads why the stack did not come up
  if [ "$engine" = docker ]; then
    echo "docker compose ps and docker compose logs"
  else
    echo "$(status_text) and $(journal_text) -u corelata-migrate -u corelata-api -u corelata-worker"
  fi
}
