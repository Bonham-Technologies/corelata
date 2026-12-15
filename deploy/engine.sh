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
    echo /etc/containers/systemd
  fi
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
