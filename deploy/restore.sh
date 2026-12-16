#!/usr/bin/env bash
# Restore a backup made by backup.sh (operator guide, "Restore"). It REPLACES all of Corelata's
# data with the backup's, except the access audit's audit/ directory on the files volume, which it
# keeps as it is. Run it from the install directory, with Docker Compose or Podman as
# install.sh recorded in .engine; on rootless Podman, as the user the units run as (CRL-215).
# Usage: ./restore.sh [--yes] DB_DUMP FILES_ARCHIVE
set -euo pipefail
die() { echo "error: $*" >&2; exit 1; }
usage() { echo "usage: ./restore.sh [--yes] DB_DUMP FILES_ARCHIVE" >&2; exit 2; }

yes=false
paths=()
for arg in "$@"; do
  case $arg in
    --yes) yes=true ;;
    -*) usage ;;
    *) paths+=("$arg") ;;
  esac
done
[ ${#paths[@]} -eq 2 ] || usage
for p in "${paths[@]}"; do [ -f "$p" ] || die "$p is not a file"; done
db="$(cd "$(dirname "${paths[0]}")" && pwd)/$(basename "${paths[0]}")"
archive="$(cd "$(dirname "${paths[1]}")" && pwd)/$(basename "${paths[1]}")"
cd "$(dirname "$0")"
# shellcheck disable=SC1091  # engine.sh: beside this script, in the bundle and in deploy/
. ./engine.sh
# shellcheck disable=SC2034  # read by engine.sh's helpers
engine=$(engine_recorded)
if [ "$engine" = podman ]; then check_scope; fi # as the user (or root) .podman-scope names

# 1. Check both inputs before anything is stopped or changed.
{ gzip -t "$archive" && tar -tzf "$archive" >/dev/null; } 2>/dev/null \
  || die "$archive is not a valid files archive (corelata-files-*.tar.gz); the order is DB_DUMP then FILES_ARCHIVE"
start_db >/dev/null || die "could not start the database; see the message above"
db_exec pg_restore -l <"$db" >/dev/null 2>&1 \
  || die "$db is not a valid database dump (corelata-db-*.dump); the order is DB_DUMP then FILES_ARCHIVE"

# Every exit from here on runs on_exit: an error, a refusal, Ctrl-C or a TERM (the INT and
# TERM traps exit, which runs the EXIT trap). It removes psql's message file and, once api and
# worker were stopped, brings Corelata back up after a failure.
psql_err=""
stopped=false
on_exit() {
  local rc=$?
  [ -z "$psql_err" ] || rm -f "$psql_err"
  if $stopped && [ $rc -ne 0 ]; then
    if [ $rc -eq 130 ] || [ $rc -eq 143 ]; then
      echo "restore.sh: interrupted after stopping Corelata; the database may be restored but not the files. Run ./restore.sh again with the same two files." >&2
    fi
    start_all >/dev/null 2>&1 || echo "error: Corelata could not be restarted; run $(start_text)" >&2
  fi
}
trap on_exit EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# restore.sh empties and refills `public` only. Anything else in the database (an extension's
# schema, a reporting schema someone added) would be left out of step with the restored data,
# so it is refused here, before anything is stopped. psql's stderr goes to a file of its own, so
# a warning from the container engine can never be read as a schema name, and a failure shows why.
psql_err=$(mktemp "${TMPDIR:-/tmp}/corelata-restore.XXXXXX")
if ! foreign=$(db_exec psql -X -q -t -A -U corelata -d corelata -c \
  "SELECT nspname FROM pg_namespace WHERE nspname NOT IN ('public', 'pg_catalog', 'information_schema') AND left(nspname, 3) <> 'pg_' ORDER BY 1" 2>"$psql_err" | tr '\n' ' ' | sed 's/ *$//'); then
  echo "error: could not list the database's schemas; is the database up ($(status_text))?" >&2
  if [ -s "$psql_err" ]; then
    echo "psql said:" >&2
    sed 's/^/  /' "$psql_err" >&2
  fi
  exit 1
fi
rm -f "$psql_err"
psql_err=""
[ -z "$foreign" ] || die "the database holds schemas restore.sh does not manage: $foreign; move or drop them, then run the restore again"

if ! $yes; then
  [ -t 0 ] || die "this needs a terminal to confirm; add --yes to restore without asking"
  read -r -p "This replaces all Corelata data with the backup (audit/ on the files volume is kept as it is). Type 'restore' to go on: " answer
  [ "$answer" = restore ] || die "nothing was restored"
fi

# 2. From here on, on_exit brings Corelata back up if anything fails.
stopped=true
stop_app >/dev/null || die "could not stop Corelata; nothing was changed"
# One transaction: empty the schema (a newer version's tables too; everything Corelata and its
# job queue create lives in public), then the dump's SQL. COMMIT is sent only when pg_restore
# read the whole dump, so a failure anywhere leaves the database as it was.
db_exec sh -c 'set -o pipefail
  { echo "SET client_min_messages = warning; BEGIN; DROP SCHEMA public CASCADE;"
    echo "CREATE SCHEMA public AUTHORIZATION pg_database_owner; GRANT USAGE ON SCHEMA public TO PUBLIC;"
    pg_restore --no-owner -f - && echo "COMMIT;"
  } | psql -X -q -v ON_ERROR_STOP=1 -U corelata -d corelata' <"$db" >/dev/null \
  || die "the database restore failed and was rolled back; Corelata is being restarted with the data as it was before the restore"
# The files volume is emptied and refilled, except audit/, where `audit.sink: file` writes the
# access audit by default: it is neither deleted nor overwritten by the archive's copy, so events
# logged since the backup survive (a live volume without audit/ gets none either). find uses
# `! -path`, not -prune: -delete implies -depth, where -prune does nothing. --anchored must stay
# before both --exclude options: GNU tar applies it only to the patterns after it, and anchored,
# they match only the top-level audit, so a stored file under, say, runs/.../audit is restored.
# ./audit matches backup.sh's member names, audit those of an archive made without the ./ prefix.
rc=0
files_run sh \
  -c 'find /data/files -mindepth 1 ! -path /data/files/audit ! -path "/data/files/audit/*" -delete || exit 3
    tar -C /data/files --anchored --exclude=./audit --exclude=audit -xzf - || exit 4' <"$archive" || rc=$?
case $rc in
  0) ;;
  3) die "the old files could not be cleared, so the stored files may be partly removed; the database is restored; run ./restore.sh again" ;;
  *) die "the files restore failed after the old files were removed; the database is restored but the stored files are incomplete; run ./restore.sh again with a good archive" ;;
esac
stopped=false
start_all --wait >/dev/null || die "Corelata did not become healthy after the restore; see $(logs_text)"
echo "Restored $db and $archive"
echo "The access audit in audit/ on the files volume was left as it was; the backup's copy stays in $archive"
