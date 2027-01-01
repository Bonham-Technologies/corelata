# Corelata hosted demo

A hosted, password-protected Corelata for demonstrations, built like Coglossa's preview: Vercel is
the front door, Modal runs the backend and scales to zero, Supabase holds the data, and OpenRouter
serves the language models. The design is Part B of
`docs/superpowers/specs/2026-10-20-corelata-design-system-and-hosted-demo.md` (with its §23
amendments); the M19 plan's "Provisioning and deploy" section is the step list the controller
followed. The air-gapped install is in `docs/operator-guide.md` and is unaffected by anything here:
everything in this directory is optional and off unless a config turns it on.

The demo's address is `https://demo.corelata.tech`, the `CORELATA_SITE_URL` variable that the
deploy workflow's smoke test signs in at. The Vercel project `corelata-demo` still answers on its
own vercel.app address too. Two logins exist: `people-first` (the demo team's) and `ci` (the smoke
test's).

The demo stays out of search results (CRL-98): the front door's middleware (`lib/respond.ts`) sends
`X-Robots-Tag: noindex, nofollow` on every response, and `/robots.txt` (`static/robots.txt`, open
signed out) disallows everything. The public site under `site/` sends neither.

## What runs where

| Part | Runs | Cost when idle |
|---|---|---|
| Vercel project `corelata-demo` (`deploy/hosted/vercel`, team `bonham-technologies`) | always | already paid (Pro) |
| Supabase: database `corelata` and bucket `corelata-files` in Coglossa's project `coglossa-preview` | always | nothing new |
| Modal `api`, `worker`, `kick` | on demand | $0 (inside the workspace's included credit) |
| Modal `cron` (every 5 min), `purge` (daily, 03:17 UTC) | a few seconds of CPU | cents per month |
| OpenRouter | per token | $0 |

The Modal app is `corelata`. Its web endpoints are `https://<workspace>--corelata-api.modal.run`
and `https://<workspace>--corelata-kick.modal.run`. Both require Modal proxy auth: a request
without the workspace's proxy-auth token (headers `Modal-Key` and `Modal-Secret`) is refused by
Modal and starts no container. The token is Coglossa's, shared by the workspace, so the API also
checks Corelata's own proxy secret (`X-Corelata-Proxy-Secret`) and the kick its own bearer token:
Coglossa's front door, which holds the same Modal token, cannot use Corelata's API. Both checks
fail closed: an empty secret or token refuses everything (only `/api/health` is open), and a
websocket without the secret is closed.

| Function | What it does |
|---|---|
| `api` | the REST API (one container, 1 CPU); listens for progress through the session pooler while awake |
| `worker` | a burst worker: drains the queue, then exits (2 CPU, at most 2 containers) |
| `kick` | starts a worker; the API posts to it after each queued job |
| `cron` | every 5 minutes: fails orphaned runs and discoveries past their limits, then starts a worker if a job waits with none alive, or a dead worker left jobs stalled; a connection that timed out is tried once more (below) |
| `purge` | daily: deletes closed jobs older than `worker.job_retention_days` |
| `migrate`, `doctor`, `seed` | run by hand (`modal run deploy/hosted/modal/app.py::<name>`) |

## Coglossa's data is never touched

Corelata shares Coglossa's Supabase project, but not its data. Corelata uses only the database
`corelata` (the pooler URL's path is `/corelata`) and the bucket `corelata-files`. Coglossa's
database and the bucket `coglossa-files` are never read, written, emptied or dropped by anything
here. Every Modal function that touches the database refuses, before connecting, any URL whose
effective database (as libpq reads it, so `?dbname=`, `service=` and the like count) is not
exactly `corelata`. Do not use the Supabase dashboard's SQL editor or the Supabase connector for
Corelata's data: they run on the project's default database, which is Coglossa's. Use
`deploy/hosted/modal/start_clean.py`, which refuses any other database or bucket.

## Secrets

The values live in `~/.config/corelata/hosted.env` (mode 600, never committed or printed). No
secret is in this repository; `corelata.hosted.yaml` names the variables, and the account-specific
URLs and the region are filled in from the Modal Secret when a container starts.

| Variable | Lives in | Notes |
|---|---|---|
| `OPENROUTER_API_KEY` | Modal Secret | The existing key (`CORELATA_OPENROUTER_KEY`), with its $25 credit limit |
| `CORELATA_DATABASE_URL` | Modal Secret | The session-pooler URL (port 5432) with path `/corelata` and `?sslmode=require` |
| `CORELATA_S3_ACCESS_KEY_ID`, `CORELATA_S3_SECRET_ACCESS_KEY` | Modal Secret | The project's Storage S3 keys (Coglossa's, project-wide; server side only) |
| `CORELATA_S3_ENDPOINT`, `CORELATA_S3_REGION` | Modal Secret | `https://<ref>.storage.supabase.co/storage/v1/s3`, `ca-central-1` |
| `CORELATA_PROXY_SECRET` | Modal Secret and Vercel env | 32 random bytes, Corelata's own; the same value in both |
| `CORELATA_MODAL_KEY`, `CORELATA_MODAL_SECRET` | Modal Secret and Vercel env | The workspace proxy-auth token (`wk-…`, `ws-…`), Coglossa's |
| `CORELATA_KICK_TOKEN` | Modal Secret | 32 random bytes |
| `CORELATA_KICK_URL` | Modal Secret | The deployed `corelata-kick` URL (no user name or password in it) |
| `CORELATA_SESSION_SECRET`, `CORELATA_USERS`, `CORELATA_API_ORIGIN` | Vercel env | |
| `CORELATA_SMOKE_PASSWORD` | `hosted.env` | The `ci` login's password, for the smoke test |

"Modal Secret" is `corelata-hosted`, which every function reads.

## Logins

`CORELATA_USERS` is one JSON object: `{"name": "pbkdf2_sha256$…", …}` or, as Coglossa writes
them, `{"name": {"hash": "…", "groups": [...]}}`. Corelata has no roles and ignores the groups.

- `people-first`: the demo team's login. Each demo is to set its own password and hash for it: make
  this one's line with `add-user.mjs` (below), so that a password that gets out opens one demo only.
- `ci`: the smoke test's login.

To add someone: `node --experimental-strip-types deploy/hosted/add-user.mjs <name>` (Node 22.6 or
later) asks for a password and prints the line to add. Names must be printable ASCII. The hashes
contain `$`: put the whole value in single quotes in a shell.

## Deploying

The controller deploys by hand from its own machine, as Coglossa's preview is deployed. Run the
Modal commands from the repository root with a Modal client pinned to the image's version:
`uv tool install modal --with-requirements deploy/hosted/modal/requirements.txt` (after a
Dependabot bump of that file, run it again with `--force`).

1. `modal run deploy/hosted/modal/app.py::migrate` (migrations only move forward).
2. `modal deploy deploy/hosted/modal/app.py`.
3. `modal run deploy/hosted/modal/app.py::doctor`: the config, the models, the database and the
   storage; any FAIL fails the run, so fix what it names and repeat from the step that set it.
4. `modal run deploy/hosted/modal/app.py::seed`: queues the example report ("Example: Varna
   port") when that project does not exist yet, then starts the deployed worker. It does nothing
   on a database that already has it.
5. The front door: `deploy/hosted/vercel/build.sh`, then from `deploy/hosted/vercel`,
   `npx --yes vercel@61.1.0 deploy --prod --yes --scope bonham-technologies`. The project's Root
   Directory stays empty; `.vercelignore` keeps the built `public/` in the upload.
6. The smoke test (six checks: sign-in, the session through the proxy, Modal's refusal without
   its token, the API's refusal without the proxy secret, health, the example project):
   `CORELATA_SMOKE_PASSWORD=… CORELATA_MODAL_KEY=… CORELATA_MODAL_SECRET=… uv run --with httpx python deploy/hosted/smoke.py --site <site> --api-origin <api> --user ci`

`.github/workflows/hosted.yml` does the same on its own, with no one approving the run, once the
owner adds its tokens (`MODAL_TOKEN_ID`, `MODAL_TOKEN_SECRET`, `VERCEL_TOKEN`, `VERCEL_ORG_ID`,
`VERCEL_PROJECT_ID`, `CORELATA_SMOKE_PASSWORD`, `CORELATA_MODAL_KEY`, `CORELATA_MODAL_SECRET`,
and the variables `CORELATA_SITE_URL`, `CORELATA_API_ORIGIN`). The tokens are secrets of the
`hosted` Environment (Settings, Environments); keep no copy at repository level, where any
workflow could read it. Three things gate a deploy:

- The `hosted` Environment allows deployments only from `main`. GitHub creates the Environment
  without protection the first time a job names it, so set that branch rule before adding the
  tokens.
- A push deploys only after `ci` succeeds on a push to `main` from this repository. Running it by
  hand (`workflow_dispatch`) deploys `main` with no CI gate, and only from `main`.
- The run ends with the six-check smoke test (step 6 above). A failing check fails the run, but
  the new version is already live by then (Rollback, under Checks and operations).

Without `MODAL_TOKEN_ID` and `VERCEL_TOKEN` it skips with a notice. If the deploy ran but a smoke
input is missing, it ends with a warning naming the missing input (never its value).

The Modal proxy-auth token (`CORELATA_MODAL_KEY`, `CORELATA_MODAL_SECRET`) must be allowed in
Modal's `main` environment: `modal workspace proxy-tokens allow <wk-id> main`, where `<wk-id>` is
the token's id. Modal refuses an environment-scoped token that is allowed in no environment with
a 401, so the smoke test fails.

## Progress, uploads and the stream

- The API keeps one `LISTEN` connection on the session pooler while it is awake (spike S2: 10 of
  10 notifications, worst 0.117 s). While the connection is down the feed reads every
  `api.progress_poll_s` (1 s) instead.
- The progress stream sends `retry: 3000`, the current state at once, a comment every 15 s and
  ends after the terminal event. Spike S1 (2026-10-21, `docs/m19-followups.md`) held streams
  through Vercel for 40 s and 104 s, one of them idle for about 65 s on keep-alive comments alone,
  and Vercel cut neither; whether it caps a stream past 120 s is unmeasured, because a report
  finishes in about 40 s when a worker slot is free. Both cases are handled: if Vercel ends a
  stream, the browser reconnects after 3 s and the first event carries the current state; if a
  reconnect fails, the page reads the run every 3 s.
- Measured on the live demo (spike S2's second half): each stage change reaches the browser
  about 2 s after the stage before it ends.
- Uploads are capped at 4 MB (`api.max_upload_mb: 4`): Vercel refuses request bodies over about
  4.5 MB with its own 413.

## Checks and operations

- `modal run deploy/hosted/modal/app.py::doctor` checks the config, the models, the database, the
  bucket, the kick URL (named, never called) and the proxy secret. It exits non-zero on any
  failure.
- Rollback: deploy an earlier commit. Migrations only move forward.
- Backups: Supabase's daily database backups. The bucket has none, which is acceptable for a demo.
- Logs: Modal (one day on the Starter plan) and Vercel. What the cron logs, and the alert rule over
  it: Cron events and the alert rule, below.
- CI (`ci.yml`, on every pull request and every push to `main`; both jobs feed `ci-status`)
  imports the Modal app without an account (`deploy/hosted/modal/check_app.py`) and runs the
  settings, start-clean, cron and smoke tests (`hosted-modal`), and the front door's Vitest and `tsc`
  (`hosted-web`). To run them locally:

  ```
  # hosted-web
  cd deploy/hosted/vercel && pnpm install --frozen-lockfile && pnpm typecheck && pnpm test

  # hosted-modal (from engine/, after `uv sync --all-groups`; pins as in ci.yml)
  CORELATA_FORBID_SKIP=1 uv run --with pyyaml==6.0.5 --with fastapi==0.168.4 --with httpx \
    --with opentelemetry-api==1.45.3 \
    python -m pytest ../deploy/hosted/modal ../deploy/hosted/test_smoke.py \
    -q -p no:cacheprovider --no-cov --rootdir ../deploy/hosted/modal
  cd .. && uv run --no-project --with-requirements deploy/hosted/modal/requirements.txt \
    python deploy/hosted/modal/check_app.py
  ```
- Every signed-in person sees every project; the demo fills up. To start clean, empty Corelata's
  tables and files, then seed again (from `engine/`):

  ```
  set -a; . ~/.config/corelata/hosted.env; set +a
  uv run --extra s3 python ../deploy/hosted/modal/start_clean.py --yes
  cd .. && modal run deploy/hosted/modal/app.py::seed
  ```

- Teardown, only on the owner's word: `modal app stop corelata`; `DROP DATABASE corelata WITH
  (FORCE)` (Postgres cannot drop the database a session is connected to, so this one statement
  runs from a session on the project's `postgres` database and changes nothing in it); delete
  the bucket `corelata-files` (Storage, that bucket only); remove the Vercel project
  `corelata-demo`.

## Cron events and the alert rule

Every run of `cron` prints JSON lines to its log (`deploy/hosted/modal/ticks.py`): one for each
attempt at a step (`"kind": "phase"`), then exactly one for the run (`"kind": "tick"`). Coglossa's
cron is to print the same lines under its own name, so one rule can read both. Only these lines
are telemetry. The sweep's own warnings about a run or discovery it failed are separate, on stderr,
and name it. Logs that can quote the database's message are silenced in this function.

| Field | Values |
|---|---|
| `event`, `v` | `hosted_cron`, `1` |
| `kind` | `phase` or `tick` |
| `tick` | a random id, the same on every line of one run |
| `ts` | when the line was written, UTC |
| `app` | `corelata` |
| `dependency` | what the step needs: `shared-postgres` (the Supabase project both demos share), `modal` for the spawn, `corelata-config` for the config guard; on a run's last line, the failed step's, or else `shared-postgres` |
| `phase` | `config_guard`, `orphan_sweep`, `discovery_expiry`, `queue_check`, `spawn`; on a run's last line, the step that failed or was cancelled, or null |
| `attempt` | which attempt at the step this was; on a run's last line, the failed step's, or else the most any step took: 1, or 2 when a step was tried again |
| `elapsed_ms` | how long the step, or the whole run, took |
| `outcome` | a step: `ok`, `failed`, `cancelled`; a run: `idle` (nothing needs a worker, and none is alive), `live_worker`, `spawn_requested` (a worker was asked for, which does not say that a job finished), `failed`, `cancelled` |
| `error` | the exception's class, from the fixed list in `ticks.py`, or `other`; never a message |
| `decision` | `unknown` until the queue is read, then `none`, `live_worker` or `spawn` |
| `due`, `stalled` | whether a job waits, and whether a dead worker left one; null until the queue is read |

A failed run still fails in Modal, as `CronFailed: <step>: <class>`. The driver's own message holds
the host and the user, so it is not shown; `doctor` prints the details of a bad config or database.

A step whose connection to the database timed out is tried once more, 1 to 4 seconds later
(`engine/corelata/worker/connect_retry.py`). Each sweep makes its own connection and is tried again
only when that connection was never made: once it was, its changes may have been saved, so the
failure waits for the next run, five minutes later. The queue check only reads, so it may be read
again; the sweeps before it are not repeated. A step has 75 seconds for both tries and the pause,
then it is cancelled (`TimeoutError`). A failure that may last (a wrong password, a refused
connection, a missing table) is not tried again, and nor is the spawn: a run asks for a worker at
most once.

The rule (`deploy/hosted/modal/cron_rule.py`) is offline and read-only. It reads those lines, prints
what is wrong as JSON, and sends nothing. For each app it is given:

- **Warning** on the first failed run. **Critical** after two in a row, or 12 minutes without a
  successful run, counted from the last one or from when monitoring started. Silence counts, and
  only silence shows a run that Modal killed at its time limit, since such a run writes no last line.
- Only a run's last line counts, once however often the log repeats it, so a failed attempt that a
  retry made good is no failure. A cancelled run is neither a success nor a failure.
- **Over** after two successful runs in a row with nothing due and nothing stalled. Work that is
  due while a worker is alive counts as waiting here too.
- **Backlog**, apart from the level: three runs in a row that found work due or stalled. A long
  report on a busy worker can cause it, so it is a prompt to look, not a failure.
- Incidents on the same dependency that overlap, or start within 10 minutes of each other, are one,
  which stays open, at the worst level it reached, until every app in it has recovered. An app that
  has only gone silent is under `modal`.

To read the last two hours (the Modal log keeps one day), from the repository root, with
`--app` naming when the window starts:

```sh
modal app logs corelata --since 2h --source stdout --search hosted_cron \
  | python deploy/hosted/modal/cron_rule.py --app "corelata=$(date -u -d '2 hours ago' +%FT%TZ)"
```

(`date -u -v-2H +%FT%TZ` on macOS.) An incident that began before the window looks as if it began
in it. `unreadable_lines` counts lines that name the event but could not be read.

An example with made-up lines, shaped like the outage of 2026-12-22: both apps fail twice, 52
seconds apart. Coglossa is over it, while Corelata has had only one clean run, so the one incident
is still open.

<!-- cron-rule example -->

```sh
python deploy/hosted/modal/cron_rule.py deploy/hosted/modal/cron_events.example.jsonl \
  --app coglossa=2026-12-22T22:30:00Z --app corelata=2026-12-22T22:30:00Z \
  --now 2026-12-22T22:54:00Z
```

```json
{
  "now": "2026-12-22T22:54:00Z",
  "level": "critical",
  "apps": {
    "coglossa": {
      "state": "clear",
      "last_success": "2026-12-22T22:52:58Z"
    },
    "corelata": {
      "state": "recovering",
      "last_success": "2026-12-22T22:53:50Z"
    }
  },
  "incidents": [
    {
      "dependency": "shared-postgres",
      "level": "critical",
      "opened": "2026-12-22T22:37:58Z",
      "cleared": null,
      "apps": [
        {
          "app": "coglossa",
          "state": "clear",
          "opened": "2026-12-22T22:37:58Z",
          "cleared": "2026-12-22T22:52:58Z",
          "failed_ticks": 2
        },
        {
          "app": "corelata",
          "state": "recovering",
          "opened": "2026-12-22T22:38:50Z",
          "cleared": null,
          "failed_ticks": 2
        }
      ]
    }
  ],
  "backlog": [],
  "unreadable_lines": 0
}
```

<!-- cron-rule example -->

## Revoking access

A session is tied to the user's name.
- To sign one person out, remove them from `CORELATA_USERS`. Their cookie is refused on the next
  request.
- To sign everyone out, rotate `CORELATA_SESSION_SECRET`.

Redeploy the Vercel project after changing either variable.

## Costs and spending limits

All three are set before the URL is shared.
- OpenRouter: the key's $25 credit limit.
- Modal: the workspace budget, shared with Coglossa's GPU scorer; Corelata adds only CPU time.
- `api.max_upload_mb: 4`.

An open browser tab on a report being written keeps the API container awake (about $0.05/hour).

## Database connections

The pooler and the project's connection limit are shared with Coglossa's preview. Corelata runs
one API container (`max_containers=1`: a SQLAlchemy pool, the job queue's pool and the `LISTEN`
connection) and at most two workers (`max_containers=2`). The config has no pool-size setting;
Coglossa's README sets the session pooler's Pool Size to 40 for the project.
