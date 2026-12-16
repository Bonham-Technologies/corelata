#!/usr/bin/env bash
# Tests restore.sh's validation against a stub `docker` that records its calls: a bad input must be
# refused before any service is stopped. Usage: deploy/tests/test-restore.sh
set -euo pipefail
deploy=$(cd "$(dirname "$0")/.." && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
fail() { echo "FAIL: $*" >&2; exit 1; }

mkdir -p "$work/bin" "$work/src" "$work/tmp"
cat >"$work/bin/docker" <<'EOF'
#!/usr/bin/env bash
echo "$*" >>"$DOCKER_LOG"
case "$*" in
  *"pg_namespace"*)
    # the restore runs in a process group of its own (set -m below): signal all of it
    [ -z "${STUB_SCHEMA_SIGNAL:-}" ] || kill -"$STUB_SCHEMA_SIGNAL" 0
    [ -z "${STUB_SCHEMA_STDERR:-}" ] || echo "$STUB_SCHEMA_STDERR" >&2
    [ -z "${STUB_SCHEMA_RC:-}" ] || exit "$STUB_SCHEMA_RC"
    printf '%s\n' ${STUB_SCHEMAS:-} ;;
  *"compose stop api worker"*) exit "${STUB_STOP_RC:-0}" ;;
  *"pg_restore -l"*) [ -z "${STUB_BAD_DUMP:-}" ] || exit 1 ;;
  *"--entrypoint sh"*)
    [ -z "${STUB_FILES_RC:-}" ] || exit "$STUB_FILES_RC"
    # with STUB_FILES_ROOT, run the container's script for real on that directory, the archive on stdin
    if [ -n "${STUB_FILES_ROOT:-}" ]; then
      script=${*: -1}
      exec sh -c "${script//\/data\/files/$STUB_FILES_ROOT}"
    fi ;;
  *"exec -T postgres sh -c"*)
    # the first command after the services were stopped
    [ -z "${STUB_DB_SIGNAL:-}" ] || kill -"$STUB_DB_SIGNAL" 0
    exit "${STUB_DB_RC:-0}" ;;
esac
EOF
chmod +x "$work/bin/docker"
export PATH="$work/bin:$PATH"

echo hello >"$work/src/a.txt"
tar -czf "$work/files.tar.gz" -C "$work/src" .
echo dump >"$work/db.dump"
echo "not gzip" >"$work/bad.tar.gz"

restore() {  # runs restore.sh with --yes; output in $work/out, docker calls in $work/log
  : >"$work/log"
  local rc=0
  TMPDIR="$work/tmp" DOCKER_LOG="$work/log" "$deploy/restore.sh" --yes "$@" >"$work/out" 2>&1 || rc=$?
  # whatever the outcome, restore.sh leaves no temporary file behind
  [ -z "$(ls -A "$work/tmp")" ] || fail "a temporary file was left behind: $(ls -A "$work/tmp")"
  return "$rc"
}

if restore "$work/db.dump" "$work/bad.tar.gz"; then fail "a bad archive was accepted"; fi
grep -q "^error: .*bad.tar.gz is not a valid files archive" "$work/out" || fail "bad archive: $(cat "$work/out")"
! grep -q "stop" "$work/log" || fail "bad archive: services were stopped"
echo "ok - a bad files archive is refused before anything is stopped"

if restore "$work/files.tar.gz" "$work/db.dump"; then fail "swapped arguments were accepted"; fi
grep -q "^error: .*db.dump is not a valid files archive" "$work/out" || fail "swapped: $(cat "$work/out")"
! grep -q "stop" "$work/log" || fail "swapped: services were stopped"
echo "ok - swapped arguments are refused"

if STUB_BAD_DUMP=1 restore "$work/db.dump" "$work/files.tar.gz"; then fail "a bad dump was accepted"; fi
grep -q "^error: .*db.dump is not a valid database dump" "$work/out" || fail "bad dump: $(cat "$work/out")"
! grep -q "stop" "$work/log" || fail "bad dump: services were stopped"
echo "ok - a bad database dump is refused before anything is stopped"

if "$deploy/restore.sh" "$work/db.dump" "$work/files.tar.gz" </dev/null >"$work/out" 2>&1; then fail "no terminal, no --yes"; fi
grep -q "^error: this needs a terminal" "$work/out" || fail "no tty: $(cat "$work/out")"
echo "ok - no terminal and no --yes is refused"

restore "$work/db.dump" "$work/files.tar.gz" || fail "good restore: $(cat "$work/out")"
grep -q "^compose stop api worker" "$work/log" || fail "good restore: no stop"
# a backup from before a schema-changing upgrade: the newer tables must go too, in the same
# transaction as the restore (the air-gap test restores over a newer schema for real)
grep -q "BEGIN; DROP SCHEMA public CASCADE;" "$work/log" || fail "good restore: the schema is not emptied first"
grep -q 'pg_restore --no-owner -f - && echo "COMMIT;"' "$work/log" || fail "good restore: COMMIT does not wait for pg_restore"
grep -q "compose exec -T postgres sh -c .*DROP SCHEMA public CASCADE.*pg_restore --no-owner" <<<"$(tr '\n' ' ' <"$work/log")" \
  || fail "good restore: DROP SCHEMA and pg_restore are not in one exec call"
grep -q "^compose run --rm --no-deps -T --entrypoint sh worker" "$work/log" || fail "good restore: no files restore"
[ "$(tail -n1 "$work/log")" = "compose up -d --wait" ] || fail "good restore: not restarted: $(cat "$work/log")"
echo "ok - a good restore stops, restores and restarts"

if STUB_FILES_RC=4 restore "$work/db.dump" "$work/files.tar.gz"; then fail "a files failure was ignored"; fi
grep -q "^error: the files restore failed after the old files were removed" "$work/out" || fail "files fail: $(cat "$work/out")"
[ "$(tail -n1 "$work/log")" = "compose up -d" ] || fail "files fail: not restarted: $(cat "$work/log")"
echo "ok - a files failure says so and restarts Corelata"

if STUB_DB_RC=5 restore "$work/db.dump" "$work/files.tar.gz"; then fail "a database failure was ignored"; fi
grep -q "^error: the database restore failed and was rolled back" "$work/out" || fail "db fail: $(cat "$work/out")"
! grep -q -e "--entrypoint sh worker" "$work/log" || fail "db fail: the files were touched: $(cat "$work/log")"
[ "$(tail -n1 "$work/log")" = "compose up -d" ] || fail "db fail: not restarted: $(cat "$work/log")"
echo "ok - a database failure leaves the files alone and restarts Corelata"

if STUB_SCHEMAS="analytics audit" restore "$work/db.dump" "$work/files.tar.gz"; then fail "foreign schemas were accepted"; fi
grep -q "^error: the database holds schemas restore.sh does not manage: analytics audit" "$work/out" || fail "schemas: $(cat "$work/out")"
! grep -q "stop" "$work/log" || fail "schemas: services were stopped"
echo "ok - a foreign schema is refused before anything is stopped"

if STUB_SCHEMAS="pglogical" restore "$work/db.dump" "$work/files.tar.gz"; then fail "a pg-lookalike schema was accepted"; fi
grep -q "^error: the database holds schemas restore.sh does not manage: pglogical" "$work/out" || fail "pglogical: $(cat "$work/out")"
grep -q "left(nspname, 3)" "$work/log" || fail "the query no longer excludes only pg_ by prefix"
echo "ok - a schema that merely looks like pg_ is refused"

if STUB_SCHEMA_RC=1 restore "$work/db.dump" "$work/files.tar.gz"; then fail "a failed schema query was ignored"; fi
grep -q "^error: could not list the database's schemas" "$work/out" || fail "schema query: $(cat "$work/out")"
! grep -q "stop" "$work/log" || fail "schema query: services were stopped"
echo "ok - a failed schema query refuses the restore before anything is stopped"

refused='psql: error: connection to server on socket "/var/run/postgresql/.s.PGSQL.5432" failed: Connection refused'
if STUB_SCHEMA_RC=2 STUB_SCHEMA_STDERR="$refused" restore "$work/db.dump" "$work/files.tar.gz"; then fail "a refused connection was ignored"; fi
grep -q "^error: could not list the database's schemas" "$work/out" || fail "refused: $(cat "$work/out")"
grep -q "^psql said:$" "$work/out" || fail "refused: psql's message has no heading: $(cat "$work/out")"
grep -qF "  $refused" "$work/out" || fail "refused: psql's message is missing: $(cat "$work/out")"
! grep -q "stop" "$work/log" || fail "refused: services were stopped"
echo "ok - a refused connection shows psql's own message"

if STUB_SCHEMA_RC=1 restore "$work/db.dump" "$work/files.tar.gz"; then fail "a silent schema query failure was ignored"; fi
! grep -q "^psql said:" "$work/out" || fail "silent: an empty psql message got a heading: $(cat "$work/out")"
echo "ok - a schema query that fails silently prints no empty heading"

STUB_SCHEMA_STDERR='WARN[0000] The "X" variable is not set. Defaulting to a blank string.' \
  restore "$work/db.dump" "$work/files.tar.gz" || fail "a warning on stderr refused the restore: $(cat "$work/out")"
echo "ok - a warning on stderr is not read as a schema name"

# A signal while the schema query runs. TERM, not INT: a shell started in the background (a
# CI wrapper, a process substitution) inherits SIGINT ignored, and an ignored-on-entry signal
# can be neither trapped nor delivered; restore.sh traps both the same way. The live rehearsal
# presses Ctrl-C.
: >"$work/log"
set -m # job control: the background restore gets a process group of its own for the stub to signal
STUB_SCHEMA_SIGNAL=TERM TMPDIR="$work/tmp" DOCKER_LOG="$work/log" \
  "$deploy/restore.sh" --yes "$work/db.dump" "$work/files.tar.gz" >"$work/out" 2>&1 &
rc=0
wait $! || rc=$?
set +m
[ "$rc" = 143 ] || fail "TERM: expected exit 143, got $rc: $(cat "$work/out")"
[ -z "$(ls -A "$work/tmp")" ] || fail "TERM: psql's message file was left behind: $(ls -A "$work/tmp")"
! grep -q "stop" "$work/log" || fail "TERM: services were stopped"
! grep -q "interrupted after stopping" "$work/out" || fail "TERM: the interrupted-after-stop line appeared before the stop: $(cat "$work/out")"
echo "ok - a signal during the schema query leaves no temporary file and stops nothing"

# A signal after the services were stopped (during the database restore): Corelata comes back up.
: >"$work/log"
set -m
STUB_DB_SIGNAL=TERM TMPDIR="$work/tmp" DOCKER_LOG="$work/log" \
  "$deploy/restore.sh" --yes "$work/db.dump" "$work/files.tar.gz" >"$work/out" 2>&1 &
rc=0
wait $! || rc=$?
set +m
[ "$rc" = 143 ] || fail "TERM after stop: expected exit 143, got $rc: $(cat "$work/out")"
grep -q "^compose stop api worker" "$work/log" || fail "TERM after stop: services were not stopped: $(cat "$work/log")"
[ "$(tail -n1 "$work/log")" = "compose up -d" ] || fail "TERM after stop: not restarted: $(cat "$work/log")"
grep -qxF "restore.sh: interrupted after stopping Corelata; the database may be restored but not the files. Run ./restore.sh again with the same two files." "$work/out" \
  || fail "TERM after stop: no interrupted line: $(cat "$work/out")"
[ -z "$(ls -A "$work/tmp")" ] || fail "TERM after stop: a temporary file was left behind: $(ls -A "$work/tmp")"
echo "ok - a signal after the services were stopped restarts them and leaves no temporary file"

if STUB_FILES_RC=3 restore "$work/db.dump" "$work/files.tar.gz"; then fail "a clear failure was ignored"; fi
grep -q "^error: the old files could not be cleared" "$work/out" || fail "clear fail: $(cat "$work/out")"
[ "$(tail -n1 "$work/log")" = "compose up -d" ] || fail "clear fail: not restarted: $(cat "$work/log")"
echo "ok - a failure to clear the old files says so and restarts Corelata"

if STUB_STOP_RC=1 restore "$work/db.dump" "$work/files.tar.gz"; then fail "a stop failure was ignored"; fi
grep -q "^error: could not stop Corelata; nothing was changed" "$work/out" || fail "stop fail: $(cat "$work/out")"
! grep -q "DROP SCHEMA" "$work/log" || fail "stop fail: the database was touched"
echo "ok - a stop failure changes nothing"

restore "$work/db.dump" "$work/files.tar.gz" || fail "ordering: $(cat "$work/out")"
steps=$(sed -n -e 's/^compose stop api worker.*/stop/p' -e 's/^compose exec -T postgres sh -c.*/db/p' -e 's/^compose run --rm --no-deps -T --entrypoint sh worker.*/files/p' -e 's/^compose up -d --wait$/up/p' "$work/log" | tr '\n' ' ' | sed 's/ $//')
[ "$steps" = "stop db files up" ] || fail "ordering: expected stop db files up, got: $steps"
[ "$(grep -c "^compose exec -T postgres sh -c" "$work/log")" = 1 ] || fail "ordering: the database restore ran more than once"
echo "ok - stop, database, files, up happen once and in that order"

# The files step for real, on a directory standing in for the files volume (CRL-252): the access
# audit's audit/ is neither deleted nor overwritten; everything else is replaced by the archive.
gnu_tar=false
if grep -q "GNU tar" <<<"$(tar --version 2>/dev/null | head -n1)"; then gnu_tar=true; fi
if ! $gnu_tar; then
  echo "skip - the files-step cases need GNU tar (the image's tar); this tar is: $(tar --version 2>&1 | head -n1)"
else
  vol="$work/vol"
  live_volume() {  # a files volume with an audit file newer than the backup's, and stale files
    rm -rf "$vol" && mkdir -p "$vol/audit/nested" "$vol/audit2" "$vol/runs/r1"
    printf '{"event":"older"}\n{"event":"newer"}\n' >"$vol/audit/events.jsonl"
    echo kept >"$vol/audit/nested/f"
    echo stale >"$vol/stale.txt"
    echo stale >"$vol/.hidden"
    echo stale >"$vol/audit2/stale"
    echo stale >"$vol/runs/r1/old"
    cp -R "$vol/audit" "$work/audit.before"
  }
  # the backup: what backup.sh archives, an older audit file included
  rm -rf "$work/bk" && mkdir -p "$work/bk/audit" "$work/bk/audit2" "$work/bk/runs/r1" "$work/bk/runs/audit"
  echo '{"event":"older"}' >"$work/bk/audit/events.jsonl"
  echo restored >"$work/bk/a.txt"
  echo restored >"$work/bk/audit2/f"
  echo restored >"$work/bk/runs/r1/x"
  echo restored >"$work/bk/runs/audit/events.jsonl"
  tar -czf "$work/bk-dot.tar.gz" -C "$work/bk" .  # members ./audit/..., as backup.sh writes them
  (cd "$work/bk" && tar -czf "$work/bk-plain.tar.gz" audit audit2 a.txt runs)  # members audit/..., no ./

  for archive in bk-dot bk-plain; do
    rm -rf "$work/audit.before" && live_volume
    STUB_FILES_ROOT="$vol" restore "$work/db.dump" "$work/$archive.tar.gz" || fail "$archive: $(cat "$work/out")"
    diff -r "$work/audit.before" "$vol/audit" >/dev/null || fail "$archive: audit/ changed: $(diff -r "$work/audit.before" "$vol/audit")"
    for f in stale.txt .hidden audit2/stale runs/r1/old; do
      [ ! -e "$vol/$f" ] || fail "$archive: the stale $f survived the restore"
    done
    for f in a.txt audit2/f runs/r1/x; do
      [ "$(cat "$vol/$f" 2>/dev/null)" = restored ] || fail "$archive: $f was not restored"
    done
    echo "ok - $archive: audit/ is kept byte for byte, stale files go, the archive's other files come back"
    [ "$(cat "$vol/runs/audit/events.jsonl" 2>/dev/null)" = restored ] || fail "$archive: a stored runs/audit was not restored"
    echo "ok - $archive: only the top-level audit/ is kept; a stored runs/audit is restored"
    grep -q "audit/ on the files volume was left as it was" "$work/out" || fail "$archive: no line about audit/: $(cat "$work/out")"
    grep -q "the backup's copy stays in .*$archive.tar.gz" "$work/out" || fail "$archive: the archive's copy is not named: $(cat "$work/out")"
    [ "$(tail -n1 "$work/out")" = "$(grep "audit/ on the files volume" "$work/out")" ] || fail "$archive: the audit line is not last: $(cat "$work/out")"
    echo "ok - $archive: restore.sh ends by saying audit/ was kept and the backup's copy stays in the archive"
  done

  rm -rf "$vol" && mkdir -p "$vol" && echo stale >"$vol/stale.txt"
  STUB_FILES_ROOT="$vol" restore "$work/db.dump" "$work/bk-dot.tar.gz" || fail "no live audit: $(cat "$work/out")"
  [ ! -e "$vol/audit" ] || fail "no live audit: the archive's audit/ was created: $(ls -R "$vol/audit")"
  [ "$(cat "$vol/a.txt" 2>/dev/null)" = restored ] || fail "no live audit: a.txt was not restored"
  [ ! -e "$vol/stale.txt" ] || fail "no live audit: the stale file survived"
  echo "ok - with no live audit/, the archive's copy is not restored"
fi

# --- Podman (CRL-215) ---------------------------------------------------------------------
# An install directory whose .engine says podman, with stubs for podman and systemctl that
# record their calls in the same log; rootless whoever runs the test.
mkdir -p "$work/pbin" "$work/inst"
cat >"$work/pbin/podman" <<'EOF'
#!/usr/bin/env bash
echo "podman $*" >>"$DOCKER_LOG"
case "$*" in
  *"pg_namespace"*) printf '%s\n' ${STUB_SCHEMAS:-} ;;
  *"pg_dump"*) echo dump ;;
  *"--entrypoint tar"*) [ -n "${STUB_FILES_RC:-}" ] && exit "$STUB_FILES_RC"; tar -czf - -C "$STUB_EMPTY" . ;;
  *"--entrypoint sh"*)
    # with STUB_FILES_ROOT, as the docker stub: the container's script for real on that directory
    if [ -n "${STUB_FILES_ROOT:-}" ]; then
      script=${*: -1}
      exec sh -c "${script//\/data\/files/$STUB_FILES_ROOT}"
    fi
    cat >/dev/null; exit "${STUB_FILES_RC:-0}" ;;
  *"exec -i corelata-postgres sh -c"*) cat >/dev/null; exit "${STUB_DB_RC:-0}" ;;
  *"healthcheck run"*) exit "${STUB_HEALTH_RC:-0}" ;;
esac
EOF
cat >"$work/pbin/systemctl" <<'EOF'
#!/usr/bin/env bash
echo "systemctl $*" >>"$DOCKER_LOG"
case "$*" in *" stop "*) exit "${STUB_STOP_RC:-0}" ;; esac
EOF
chmod +x "$work/pbin/podman" "$work/pbin/systemctl"
cp "$deploy/restore.sh" "$deploy/backup.sh" "$deploy/engine.sh" "$work/inst/"
echo 0.0.0-test >"$work/inst/VERSION"
echo podman >"$work/inst/.engine"
mkdir -p "$work/empty"

prestore() {  # restore.sh --yes in $work/inst under Podman; like restore()
  : >"$work/log"
  local rc=0
  PATH="$work/pbin:$PATH" CORELATA_PODMAN_SCOPE=user TMPDIR="$work/tmp" DOCKER_LOG="$work/log" \
    "$work/inst/restore.sh" --yes "$@" >"$work/out" 2>&1 || rc=$?
  [ -z "$(ls -A "$work/tmp")" ] || fail "podman: a temporary file was left behind: $(ls -A "$work/tmp")"
  return "$rc"
}

prestore "$work/db.dump" "$work/files.tar.gz" || fail "podman restore: $(cat "$work/out")"
if grep -q "^compose" "$work/log"; then fail "podman restore called docker compose: $(cat "$work/log")"; fi
grep -qx "systemctl --user start corelata-postgres" "$work/log" || fail "podman restore: the database was not started"
grep -q "^podman exec corelata-postgres pg_isready" "$work/log" || fail "podman restore: no wait for the database"
grep -q "^podman exec -i corelata-postgres pg_restore -l" "$work/log" || fail "podman restore: the dump was not checked"
grep -q "podman exec -i corelata-postgres sh -c .*DROP SCHEMA public CASCADE.*pg_restore --no-owner" <<<"$(tr '\n' ' ' <"$work/log")" \
  || fail "podman restore: DROP SCHEMA and pg_restore are not in one exec call"
grep -q "^podman run --rm -i --pull never --network none -v corelata_files:/data/files --entrypoint sh docker.io/corelata/app:0.0.0-test -c" "$work/log" \
  || fail "podman restore: the files were not restored through the app image: $(cat "$work/log")"
steps=$(sed -n -e 's/^systemctl --user stop corelata-api corelata-worker corelata-migrate$/stop/p' \
  -e 's/^podman exec -i corelata-postgres sh -c.*/db/p' -e 's/^podman run --rm .*--entrypoint sh .*/files/p' \
  -e 's/^systemctl --user restart corelata-migrate$/migrate/p' -e 's/^systemctl --user start corelata-api corelata-worker$/up/p' \
  -e 's/^podman healthcheck run corelata-api$/healthy/p' "$work/log" | tr '\n' ' ' | sed 's/ $//')
[ "$steps" = "stop db files migrate up healthy" ] || fail "podman restore: expected stop db files migrate up healthy, got: $steps"
echo "ok - a Podman restore stops api, worker and migrate, restores, runs migrate again and waits for the API"

if STUB_FILES_RC=4 prestore "$work/db.dump" "$work/files.tar.gz"; then fail "podman: a files failure was ignored"; fi
grep -q "^error: the files restore failed after the old files were removed" "$work/out" || fail "podman files fail: $(cat "$work/out")"
[ "$(tail -n2 "$work/log" | tr '\n' ' ')" = "systemctl --user restart corelata-migrate systemctl --user start corelata-api corelata-worker " ] \
  || fail "podman files fail: not restarted: $(cat "$work/log")"
echo "ok - a Podman restore that fails brings Corelata back up"

if STUB_HEALTH_RC=1 CORELATA_WAIT_S=0 prestore "$work/db.dump" "$work/files.tar.gz"; then
  fail "podman: an API that never became healthy was accepted"
fi
grep -q "^error: Corelata did not become healthy after the restore; see systemctl --user status corelata-postgres corelata-api corelata-worker and journalctl --user -u corelata-migrate" "$work/out" \
  || fail "podman unhealthy: $(cat "$work/out")"
echo "ok - a Podman restore names systemctl and journalctl when the API does not come up"

if STUB_STOP_RC=1 prestore "$work/db.dump" "$work/files.tar.gz"; then fail "podman: a stop failure was ignored"; fi
grep -q "^error: could not stop Corelata; nothing was changed" "$work/out" || fail "podman stop fail: $(cat "$work/out")"
! grep -q "DROP SCHEMA" "$work/log" || fail "podman stop fail: the database was touched"
echo "ok - a Podman stop failure changes nothing"

# the files step for real under Podman too (CRL-252): the same script through files_run
if $gnu_tar; then
  rm -rf "$work/audit.before" && live_volume
  STUB_FILES_ROOT="$vol" prestore "$work/db.dump" "$work/bk-dot.tar.gz" || fail "podman audit: $(cat "$work/out")"
  diff -r "$work/audit.before" "$vol/audit" >/dev/null || fail "podman audit: audit/ changed: $(diff -r "$work/audit.before" "$vol/audit")"
  [ ! -e "$vol/stale.txt" ] || fail "podman audit: the stale stale.txt survived the restore"
  [ "$(cat "$vol/a.txt" 2>/dev/null)" = restored ] || fail "podman audit: a.txt was not restored"
  [ "$(cat "$vol/runs/audit/events.jsonl" 2>/dev/null)" = restored ] || fail "podman audit: a stored runs/audit was not restored"
  echo "ok - a Podman restore keeps audit/ and restores the archive's other files"
fi

# backup.sh under Podman
: >"$work/log"
PATH="$work/pbin:$PATH" CORELATA_PODMAN_SCOPE=user STUB_EMPTY="$work/empty" DOCKER_LOG="$work/log" \
  "$work/inst/backup.sh" "$work/pbackups" >"$work/out" 2>&1 || fail "podman backup: $(cat "$work/out")"
grep -qx "podman exec -i corelata-postgres pg_dump -U corelata -d corelata --format=custom" "$work/log" \
  || fail "podman backup: no pg_dump through podman exec: $(cat "$work/log")"
grep -qx "podman run --rm -i --pull never --network none -v corelata_files:/data/files --entrypoint tar docker.io/corelata/app:0.0.0-test -C /data/files -czf - ." "$work/log" \
  || fail "podman backup: the files were not read through the app image: $(cat "$work/log")"
if ! { ls "$work/pbackups"/corelata-db-*.dump && ls "$work/pbackups"/corelata-files-*.tar.gz; } >/dev/null; then
  fail "podman backup: the two files are missing: $(ls "$work/pbackups")"
fi
if STUB_FILES_RC=1 PATH="$work/pbin:$PATH" CORELATA_PODMAN_SCOPE=user STUB_EMPTY="$work/empty" DOCKER_LOG="$work/log" \
  "$work/inst/backup.sh" "$work/pbackups2" >"$work/out" 2>&1; then fail "podman backup: a files failure was ignored"; fi
grep -q "^error: the files backup failed" "$work/out" || fail "podman backup failure: $(cat "$work/out")"
[ -z "$(ls -A "$work/pbackups2")" ] || fail "podman backup failure kept a file: $(ls -A "$work/pbackups2")"
echo "ok - backup.sh under Podman uses podman exec and a one-shot podman run"

# .podman-scope: restore.sh and backup.sh run only as the user (or root) the install runs as
echo "user:$(id -u)" >"$work/inst/.podman-scope"
prestore "$work/db.dump" "$work/files.tar.gz" || fail "podman restore in its own scope: $(cat "$work/out")"
echo system >"$work/inst/.podman-scope"
if prestore "$work/db.dump" "$work/files.tar.gz"; then fail "podman: a rootless restore of a root install was accepted"; fi
grep -q "^error: this install runs as root (system units) (.podman-scope).*run it as root (sudo)" "$work/out" \
  || fail "podman restore, wrong scope: $(cat "$work/out")"
[ ! -s "$work/log" ] || fail "podman restore, wrong scope: something ran: $(cat "$work/log")"
echo "user:4242424" >"$work/inst/.podman-scope"
: >"$work/log"
if PATH="$work/pbin:$PATH" CORELATA_PODMAN_SCOPE=user STUB_EMPTY="$work/empty" DOCKER_LOG="$work/log" \
  "$work/inst/backup.sh" "$work/pbackups3" >"$work/out" 2>&1; then fail "podman: a backup as another user was accepted"; fi
grep -q "^error: this install runs as the user with uid 4242424" "$work/out" || fail "podman backup, wrong scope: $(cat "$work/out")"
[ ! -s "$work/log" ] || fail "podman backup, wrong scope: something ran: $(cat "$work/log")"
[ -z "$(ls -A "$work/pbackups3")" ] || fail "podman backup, wrong scope: kept a file"
rm "$work/inst/.podman-scope"
echo "ok - backup.sh and restore.sh on Podman stop when .podman-scope names another user or root"

echo "restore.sh: all tests passed"
