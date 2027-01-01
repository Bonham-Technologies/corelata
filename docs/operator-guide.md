# Corelata operator guide

## 1. What Corelata is

Corelata turns source documents and an analyst's value statement (what the report is for and why it
matters) into an intelligence assessment shaped by ICD 203: key judgments with likelihood and
confidence language, sourcing, alternatives and gaps. Every claim is traced back to the passages of
the sources that support it, and the whole run (each model call, each rule check, each revision) is
kept so a reviewer can see how the report came to be. Reports export as DOCX, PDF (accessible
and archival: PDF/UA-1 and PDF/A-2a), HTML, Markdown and a JSON trace.

It runs unattended. The web app and the command line queue a run in a Postgres job queue; a worker
picks it up, writes, checks and revises the report, and stores the result. The whole stack runs on
one Linux host under Docker, or under Podman as systemd services ("Install with Podman"), and never
needs the internet: the only servers it talks to are your own OpenAI-compatible model servers.

### The bundle

```
corelata-<version>/
  images/                              the container images (Docker or Podman loads them)
  config/corelata.example.yaml         the template for your configuration
  config/corelata.demo.yaml            the configuration the demo uses
  config/packs.example/icd203-base/    the base standards pack (ICD 203 and ICD 206 rules)
  examples/                            a sample source for the demo (varna-port.txt)
  compose.yaml                         the services: database, migrate, worker, API with the web app
  compose.demo.yaml                    adds a synthetic model server, to try the stack
  install.sh  backup.sh  restore.sh    install or upgrade, back up, restore
  engine.sh                            what the three scripts share for Docker and Podman
  podman/                              the Quadlet unit templates install.sh writes for Podman
  operator-guide.md                    this guide
  sbom/                                software bills of materials (CycloneDX)
  wheels/                              the shared Python package inside the app image, for your records
  manifest.json                        version, commit, platform, image ids, Postgres digest, packs, wheel
  VERSION                              the bundle's version
  SHA256SUMS                           checksums of every file in the bundle
```

## 2. Requirements

- **Host:** Linux x86_64 with Docker Engine 24 or newer and the Compose plugin 2.24 or newer.
  Check with `docker compose version`.
- **Or, without Docker** (Red Hat Enterprise Linux ships Podman, not Docker): Podman 4.9 or newer
  with systemd, no compose tool. Podman must use the netavark network backend with aardvark-dns
  (`podman info --format '{{.Host.NetworkBackend}}'` prints `netavark`; the `aardvark-dns`
  package), which RHEL 9 and 10 use by default. Rootless, the service user needs lingering
  (`sudo loginctl enable-linger <user>`) and subordinate uids that reach uid 10001, the uid the
  containers run as (`/etc/subuid`). "Install with Podman" has the steps. What is checked: the
  project's CI installs each change's bundle under Podman 4.9 on Ubuntu 24.04 in its air-gap test
  (sealed network, a full report, a backup and a restore), rootless when the CI runner allows it,
  else as root; that job's log says which ran, so the other mode may not have been run. Not yet
  verified: Red Hat Enterprise Linux (8.10, 9 or 10), and SELinux in enforcing mode, rootless or
  as root (the units label the configuration mount for it, `:z`).
- **Software on the host:** bash, coreutils and tar.
- **Disk:** about 2 GB for the images, plus room for the bundle while you unpack it, your sources,
  the exports and your backups.
- **A model server** reachable from the host: vLLM, Ollama, TGI, a llama.cpp server or LM Studio,
  anything that exposes an OpenAI-compatible `/v1` API. It can run on the same host or elsewhere on
  your network.
- **Network:** no internet access is needed, at install or at run time.

## 3. Install

Each version is published as a GitHub release of the `Bonham-Technologies/corelata` repository
with five files; your vendor hands you these, since the air-gapped host cannot fetch them:

| File | What it is for |
| --- | --- |
| `corelata-<version>-linux-amd64.tar` | the bundle: everything you install (section 1) |
| `corelata-<version>-linux-amd64.tar.sha256` | the tar's SHA-256, to check the copy you carried in |
| `corelata-<version>-manifest.json` | the bundle's manifest, readable without unpacking the tar: version, commit, image ids, packs |
| `corelata-<version>.spdx.json` | a software bill of materials (SPDX) that lists every package locked in `api/uv.lock` and `web/pnpm-lock.yaml` at the tagged commit, including development, test and build tools and optional extras the image does not install. It does not list the images' OS packages: the bundle's `sbom/app.cdx.json` and `sbom/postgres.cdx.json` (section 1) list the images' contents |
| `SHA256SUMS` | the release's checksums: one line for each of the four files above |

The release's `SHA256SUMS` is not the bundle's own `SHA256SUMS` inside the tar (section 1): the
release's covers the other four downloads, the bundle's covers every file you unpack, and
`./install.sh` checks only the bundle's.

### Verify the release

**Before you carry the files in**, on a machine with internet access and the GitHub CLI, check
that GitHub Actions built each file from this repository. Every release asset has a signed build
provenance attestation:

```sh
sha256sum -c SHA256SUMS
gh attestation verify corelata-<version>-linux-amd64.tar --repo Bonham-Technologies/corelata
```

Run the `gh attestation verify` line for each file you want to check.

### Carry it across the air gap

Inside the air gap you can still check the checksums (`sha256sum -c SHA256SUMS`, or the tar's
`.sha256` in step 1 of "Install the bundle"), but they only prove the copy matches what you
carried in. To check the attestation itself offline, save it and GitHub's trusted root on the
connected machine and carry them in with the release (the machine inside the air gap needs the
GitHub CLI too):

```sh
gh attestation download corelata-<version>-linux-amd64.tar --repo Bonham-Technologies/corelata
gh attestation trusted-root > trusted_root.jsonl
# inside the air gap; the bundle is the .jsonl file the download wrote, named by the tar's digest
gh attestation verify corelata-<version>-linux-amd64.tar --repo Bonham-Technologies/corelata \
  --bundle sha256:<digest>.jsonl --custom-trusted-root trusted_root.jsonl
```

### Install the bundle

1. Check the copy, then unpack it:

   ```sh
   sha256sum -c corelata-<version>-linux-amd64.tar.sha256
   tar -xf corelata-<version>-linux-amd64.tar
   cd corelata-<version>
   ```

2. Run the installer:

   ```sh
   ./install.sh
   ```

   It checks every file against `SHA256SUMS`, checks for Docker Compose 2.24 or newer, loads the
   two images into Docker (on Podman, see "Install with Podman"), and creates three things if they do not exist: `config/corelata.yaml`
   (a copy of the example), `config/packs/` (a copy of `config/packs.example/`: your standards
   packs) and `.env` (a random database password, readable only by you). It never overwrites them,
   so it is safe to run again; they are not in `SHA256SUMS`, so your edits never fail the check.
   Keep `.env`: the database was created with that password.

   It also makes the YAML files in `config/`, and the packs, readable by every user of the host.
   The containers run as uid 10001 and read `config/` through a read-only mount, and a strict
   umask (027, 077) would hide the files from them. None of these is secret: model-server keys
   go in `.env`. It leaves anything else in `config/` as it is, so a TLS client key stays private
   (section 5, "TLS: your own CA and client certificates"), and names what other users cannot read.

3. Edit `config/corelata.yaml`. Three parts matter to start with (section 5 explains them):
   `backends` (your model servers), `models` (the model ids on them) and `roles` (which model does
   which job). Find a model id with `curl http://<server>:<port>/v1/models`.

4. Start it and check it:

   ```sh
   docker compose up -d --wait
   docker compose exec api corelata doctor
   ```

   `doctor` checks the configuration, the database, the files volume, the standards pack and each
   model server. For a server it reports how many models it serves and whether each model you
   configured is among them (a missing one's fix suggests up to five ids with the same prefix);
   then it sends each model a small test completion and, for a model set to `json_schema` or
   `json_object`, asks for a real gate verdict with the same schema and request builder a run
   uses, so a server that would reject a run's schema fails here, with the server's own error.
   The model you configured as auditor gets one more line, `model <key> auditor schema`: the
   auditor's schema has one required property per rule of your pack, the largest a run sends,
   and some servers limit schema size. A `roles` line warns when the writer and the auditor are
   the same model (the same config key, or two keys that serve the same model id on the same
   backend): a model tends to favour its own drafts when it audits them, so give
   `roles.auditor` a second model, preferably from a different family, when you have one; it is
   a warning only, and runs work either way. With `roles.challenger` set, a `challenger role` line
   warns the same way when the challenger is the writer's model. Every check must pass or warn; a failing check says what
   to fix. A model whose first reply to a probe is not the requested JSON gets one repair turn,
   as every call in a run does: if the repaired reply works, the line is a warning
   ("json_object output works after one repair turn") and the model can be used, at the price of
   a second request on some calls. Each chat model's last line, `model <key> context window`,
   checks that the server really has the window you configured (section 5, "Model servers",
   context windows).
   Add `--no-probe` to skip the test completions.

5. Open `http://<host>:8080` in a browser. To publish the port on this host's loopback address
   only (behind a reverse proxy, or reached through an SSH tunnel), add
   `CORELATA_HTTP_BIND=127.0.0.1` to `.env`; `CORELATA_HTTP_PORT` changes the port. Apply either
   as in "Applying changes" (section 5).

### Install with Podman

On a host with Podman and no Docker, `./install.sh` installs Corelata as systemd services that
Podman's Quadlet generator makes from unit files: no compose tool is needed. It picks Podman by
itself when Docker Compose is missing or `docker` is Podman's `podman-docker` stand-in, and when
the host already runs Corelata's units. To choose, set `CORELATA_ENGINE`:
`CORELATA_ENGINE=podman ./install.sh` (or `docker`). It records the choice in `.engine`, which
`backup.sh` and `restore.sh` read. A later run in the same directory keeps that engine, and stops
if `CORELATA_ENGINE` names the other one: each engine keeps its own volumes, so the other would
start with none of the data. To move, back up (section 8), install the bundle in a new directory
with `CORELATA_ENGINE` set and restore there. A new directory on a host whose Docker already holds
Corelata's database stays on Docker, even without Compose. The demo (section 4) runs on Docker
only.

On Podman, `install.sh` also records who the install runs as in `.podman-scope`: `user:<uid>`
(rootless) or `system` (root). Each user's units, volumes and images are their own, and root's are
separate again, so a later `install.sh`, `backup.sh` or `restore.sh` run as anyone else (`sudo` on
a rootless install, for one) stops and names the user to run it as, instead of starting Corelata
with none of its data. For the same reason `install.sh` stops when Corelata's units already exist
in the other scope (in `/etc/containers/systemd/` for a rootless run, in a user's
`~/.config/containers/systemd/` for a run as root).

Rootless is the usual setup: an ordinary account, the service user, owns the bundle directory and
runs everything, and the containers run in that user's own systemd and start at boot without a
login. Run as root, the units are system services instead: everywhere below, drop `--user` from
`systemctl --user` and `journalctl --user`.

1. As root, once: let the service user's services run without a login, and give the user
   subordinate uids if `/etc/subuid` has no line for it:

   ```sh
   sudo loginctl enable-linger corelata
   sudo usermod --add-subuids 100000-165535 --add-subgids 100000-165535 corelata
   ```

   Choose a range that no other line of `/etc/subuid` overlaps; `install.sh` stops with this
   command when the uids are missing.

2. Log in as the service user itself (ssh or the console): `sudo -u` and `su` start no systemd
   session for the user, and `systemctl --user` then fails with "Failed to connect to bus". As
   that user, check and unpack the bundle (section 3, step 1) in a directory whose path holds
   only letters, digits and `. _ - + /` (the units name it).

3. Run `./install.sh`. Besides what it does on Docker, it checks for Podman 4.9 or newer, for
   netavark and aardvark-dns, and when rootless for lingering and the subordinate uids, each with
   its fix; loads the images with `podman load`; writes `podman.env` (mode 600: the database
   password and URL, derived from `.env` at every run); writes the units into
   `~/.config/containers/systemd/` (`$XDG_CONFIG_HOME` is honoured), or `/etc/containers/systemd/`
   as root; and runs `systemctl --user daemon-reload`. A `config/corelata.yaml` it creates names a
   model server on this host `host.containers.internal`.

4. Edit `config/corelata.yaml` (section 3, step 3), then start it and check it:

   ```sh
   systemctl --user restart corelata-postgres corelata-migrate corelata-api corelata-worker
   podman exec corelata-api corelata doctor
   ```

The services are `corelata-postgres`, `corelata-migrate` (it runs at every start, as on Docker:
`corelata-api` and `corelata-worker` require it, so they start only after it succeeded, and
restarting it restarts them), `corelata-worker` and `corelata-api`, on the network `corelata`, with
the volumes `corelata_pgdata` and `corelata_files`: the names Docker Compose gives them. Their
logs go to the journal. `install.sh` writes the units from the templates in `podman/` at every run,
so change a template, not a written unit, and run `./install.sh --units-only`, which only writes
`podman.env` and the units again (no checksums, no images).

The commands of this guide, on Podman:

| On Docker | On Podman (rootless) |
| --- | --- |
| `docker compose up -d --wait` | `systemctl --user restart corelata-postgres corelata-migrate corelata-api corelata-worker` |
| `docker compose ps` | `systemctl --user status corelata-postgres corelata-api corelata-worker` and `podman ps` |
| `docker compose logs -f worker` | `journalctl --user -u corelata-worker -f` |
| `docker compose exec api corelata doctor` | `podman exec corelata-api corelata doctor` |
| `docker compose exec -T postgres psql -U corelata -d corelata` | `podman exec -i corelata-postgres psql -U corelata -d corelata` |
| `docker compose cp FILE api:/data/files/FILE` | `podman cp FILE corelata-api:/data/files/FILE` |
| `docker compose up -d --wait --force-recreate migrate api worker` | after a change to `config/`: `systemctl --user restart corelata-migrate corelata-api corelata-worker`; after a change to `.env`, run `./install.sh --units-only` first |
| `docker compose down` | `systemctl --user stop corelata-api corelata-worker corelata-migrate corelata-postgres` |
| `docker compose down -v` | the line above, then `podman volume rm corelata_pgdata corelata_files` |
| `docker image ls corelata/app` | `podman image ls corelata/app` |

`.env` is read by Podman's `--env-file`, which keeps quotes as part of a value: write
`KEY=value`, not `KEY="value"`.

## 4. Try it first (demo)

The demo needs no model server. It uses a synthetic model that answers every request with a
placeholder, so the reports are structurally complete but say nothing true. It is for seeing the
stack work. It runs on Docker only; on Podman, install as in "Install with Podman" and point
`config/corelata.yaml` at a model server.

Compose needs the database password, and the demo needs the images. Run `./install.sh` first (it
loads the images and creates `.env` with the password, which Compose reads from the current
directory). To try the demo without installing, load the images yourself
(`docker load -i images/app.tar` and `docker load -i images/postgres.tar`; `docker load` reads one archive per command) and `export CORELATA_DB_PASSWORD=demo`
before the commands below. (`make demo` is a developer shortcut in the source repository, not in
the bundle.)

```sh
docker compose -f compose.yaml -f compose.demo.yaml up -d --wait
```

The overlay names its own project, `corelata-demo`, so the demo's data never mixes with a real
installation's. Run a report from the shell, then open `http://<host>:8080` and find the project
`demo`:

```sh
docker compose -f compose.yaml -f compose.demo.yaml exec worker corelata run \
  /opt/corelata/examples/varna-port.txt --project demo \
  --statement "Varna port capacity expansion matters to shippers"
```

The command queues the run and returns; the worker does the rest. Follow it with
`corelata status <run-id>` (the id is in the command's output) run the same way, or watch it in the
web app.

Remove the demo, its data included:

```sh
docker compose -f compose.yaml -f compose.demo.yaml down -v
```

**Rehearsing an installation with the demo model.** To try backups, an upgrade and a restore
without a model server, make the overlay part of this directory's Compose setup instead of
passing `-f` each time: after `./install.sh`, add one line to `.env`:

```
COMPOSE_FILE=compose.yaml:compose.demo.yaml
```

Every plain `docker compose` command in this directory then acts on the demo stack, and so do
`backup.sh` and `restore.sh`, which run them: sections 7 to 10 apply as written, and section 10
carries the line over when it copies `.env`. In section 12 the plain `docker compose down -v`
removes only the demo stack (the `corelata-demo` project), so skip its `-f` form. Two differences: the stack reads
`config/corelata.demo.yaml` (the overlay sets it), not `config/corelata.yaml`, so editing
`config/corelata.yaml` changes nothing for this stack, and you should leave the demo file as
shipped: it is listed in the bundle's `SHA256SUMS`, and running `./install.sh` again in this
directory refuses an edited copy as a damaged bundle; and the Compose project is `corelata-demo`,
so the volumes are `corelata-demo_pgdata` and `corelata-demo_files`, not the names section 7
gives (see "Where the data is"). To move to your model servers, run `docker compose down -v` (the demo's data goes with it), remove
the line, edit `config/corelata.yaml` and start as in section 3.

Stop the demo before you start the real installation: both publish port 8080 (or set
`CORELATA_HTTP_PORT` for one of them).

## 5. Configuration

Everything is in `config/corelata.yaml`. Unknown keys are an error, so a typo is caught at start.
Relative paths are relative to the file. The database is set by the containers
(`CORELATA_DATABASE_URL`); do not add a `database` section.

### Model servers

```yaml
backends:
  local:
    base_url: http://host.docker.internal:8000/v1
    api_key_env: CORELATA_LOCAL_KEY
    max_concurrency: 4
    timeout_s: 120
```

- `base_url` ends in `/v1`, with no query string (`?…`) and no fragment (`#…`): Corelata adds
  `/chat/completions` and `/models` to it, which would land inside a query, so such a URL is a
  configuration error, as is one without `http://` or `https://` and a host, or one that
  already ends in `/chat/completions` or `/models`. From inside a container, a server running on
  the host itself is at `host.docker.internal` (the compose file maps it); on Podman it is at
  `host.containers.internal`, which Podman maps itself (Podman before 5.3 does not map
  `host.docker.internal`; an install on Podman writes the right name into a new config). A
  server elsewhere is at its own address.
- An `https://` server whose certificate your site's own CA signed needs that CA: set
  `tls.ca_file`, or the backend's own `ca_file`; a server that asks for a client certificate
  needs `client_cert` and `client_key` ("TLS: your own CA and client certificates", below).
- `api_key_env` names an environment variable that holds the key. Add the variable to `.env`
  (`CORELATA_LOCAL_KEY=...`), not to the YAML. A name with no matching variable is a configuration
  error. Leave it out for a server that needs no key.
- `max_concurrency` (default 4) caps simultaneous requests to that server; `timeout_s` (default 120)
  is the time allowed for one request. Raise `timeout_s` for a slow server or a long report. A run
  uses the cap: the digests of long sources (CRL-170), the verifier's claims and the likelihood
  probe's samples (CRL-228) are requested up to `max_concurrency` at a time. Set it to the number of
  requests the server really processes at once, so that waiting requests do not spend their
  `timeout_s` in the server's queue. Set it to 1 for a server with one slot, such as a llama.cpp
  server started with `--parallel 1` or Ollama serving one request at a time
  (`OLLAMA_NUM_PARALLEL=1`, common on a CPU-only machine); for a llama.cpp server with more slots,
  use its `--parallel` value. A vLLM server or a hosted API takes the default or more. Lower it,
  too, when requests that used to finish now time out, or when the server answers 429 or 503.
- A server that caches prompt prefixes (vLLM's prefix caching, llama.cpp's `cache_prompt`) reads
  only the changed end of a revision's request: the built-in `writer/v12` and `auditor/v8` prompts
  are the same at every iteration of a run, and their input puts what changes between a first draft
  and a revision, or between two audit passes, after the rules, the lexicon and the sources
  (CRL-206). The built-in `conveyor/v6` prompt is the same on every pass too, and its input puts the
  template, the rules and the tone before the draft (CRL-247). With `structured_output`
  `json_object` or `none` the schema is spelled out after the input, at the end of the request, so a
  schema that names the draft's claims and units (the auditor's and the conveyor's) does not split
  two passes inside the system prompt (CRL-247). A `prompts_dir` override of the writer keeps the
  reuse only if its text does not use `{{ iteration }}`, and one of the conveyor only if its text
  does not test `findings`. On a rerun from a review, `reviewer_findings` is now true at every
  iteration, not only the first draft: an override that shows its reviewer paragraph on it alone
  should also test `iteration == 0`, as `writer/v9` does, or describe the paragraph as `writer/v10`
  does.
- `stream: true` (CRL-148; default off) reads each reply as the server writes it, as server-sent
  events, instead of waiting for the whole of it. Turn it on for a server whose replies take long
  in total, such as a reasoning model's. The stored reply and the trace are the ones a whole
  reply gives; whether replies stream is not part of the config hash. While a backend streams:
  - `timeout_s` is the longest wait for the next piece of the reply, not for the whole of it:
    a reply that takes ten minutes succeeds as long as the server never goes quiet for longer
    than `timeout_s`. The first piece counts too, so on a server that holds back the reply
    until the prompt is read, leave room for that.
  - `total_timeout_s` bounds the whole reply (unset by default: no limit beyond
    `max_output_tokens` and `timeout_s`). Set it to stop a model that keeps generating; a call
    that hits it is retried like a timeout. It is a configuration error without `stream: true`.
  - Each request carries `stream: true` and `stream_options: {include_usage: true}`, so the
    server sends the token usage in its last piece; a server that sends none leaves the call's
    token counts empty, as for a whole reply without usage. A reply cut at
    `max_output_tokens` (`finish_reason: length`) is read from the last piece as before.
  - A reply that ends before its first piece (an empty stream, or only keep-alive lines, as a
    proxy or load balancer closing early gives), or a 200 whose content type is neither
    `text/event-stream` nor `application/json` (a gateway's error page), is retried like a
    timeout; the error names the content type. A stream that sends `[DONE]` with no piece, or a
    server that answers with one JSON body because it does not stream, is a permanent error
    (CRL-227).
  - A cancel ends the run within about a second, also in the middle of a stage: the run asks
    every half second, the model call in flight is dropped and its connection closed, so the
    server can stop generating (vLLM and most servers stop a request whose client hung up).
    That stage is recorded with the error `cancelled while it ran`, and the call it cut is not
    recorded. This holds for every stage of a run once any backend has `stream: true`, the
    likelihood probe, the challenger, the ranking and the re-digest after an oversize reply included; with
    none, a cancel waits for the current stage to end, as before. A poll that fails while a
    stage runs (the database briefly unreachable) is logged as a warning and the stage goes on.

  `corelata doctor` builds the backends a run builds, so its probes stream when the backend
  does. Check that your server accepts streamed requests with `stream_options` before you turn
  it on (`corelata doctor` reports a refused request).
- Context windows (CRL-211). Corelata sizes every request to the model's `context_window`
  ("Models and roles"), and a run checks that against the server only as a backstop (below). A
  server whose real window is smaller either refuses the longer requests (vLLM, OpenRouter,
  llama.cpp: the run reports the overflow and sends less) or cuts the prompt without an error, and
  then the gate, the writer and the auditor read only part of the sources. Ollama is the common
  case: its window defaults by the GPU's memory (4k tokens under 24 GiB, 32k from 24 to 48 GiB,
  256k above), its OpenAI-compatible API cannot change it, and it cuts a longer prompt instead of
  refusing it. Set the window on the server: for Ollama `OLLAMA_CONTEXT_LENGTH=32768` in its
  environment, or `PARAMETER num_ctx 32768` in a Modelfile you build with `ollama create` and
  name under `models`; for a llama.cpp server `-c 32768`; for vLLM `--max-model-len 32768`. Or
  lower `context_window` to what the server has. `corelata doctor` checks it on a
  `model <key> context window` line, after that model's other lines:
  - A server that lists the window on `/models` (vLLM and SGLang `max_model_len`, OpenRouter
    `context_length`) is compared and not probed, since such a server refuses a longer prompt:
    "configured N, server reports M; not probed" passes when M is at least N and warns, with the
    fix, when it is smaller. Nothing is sent, and the line appears under `--no-probe` too.
  - A server that lists none (Ollama, llama.cpp, LM Studio, OpenAI directly, Azure) gets, with
    probing on and once the model answered its test completion, one prompt near the configured
    window: common one-token words filling 88 percent of it, less the reply's room, with a fresh
    marker at its start, its middle and its end, and the model is asked to copy all three back.
    The reply's room is sent as the probe's own `max_tokens`: the model's `max_output_tokens`,
    at most 1024 and 1024 when unset; for a model the doctor saw reason (reasoning in its reply
    on the model line, or a test completion cut at its 50 tokens), at most 4096 and at most a
    quarter of the window, never under 1024, so its thinking has room before it copies the
    markers (CRL-240). All three back passes, with the words sent and the server's prompt token
    count. A marker missing while the server counted fewer prompt tokens than 95 percent of the
    words sent, or gave no count, fails, naming the model and each missing marker, with the
    fixes above. A marker missing while the server counted at least 95 percent of the words
    sent is a warning: the model may not have followed the instruction, or the server may have
    counted the prompt before cutting it. A refused overflow ("maximum context length",
    llama.cpp's "exceeds the available context size") fails, whether the server sends it as an
    error response or inside a streamed reply (`stream: true`). A timeout, a reply cut at the
    probe's `max_tokens` or any other refusal (a proxy's request size limit, for one) is a
    warning that the window was not checked. A server that refuses the probe's `max_tokens`
    itself is named as such: set `max_output_tokens` to the model's output limit when that is
    smaller (the probe sends the smaller of the two); a model that takes only
    `max_completion_tokens` (OpenAI's reasoning models) refuses `max_tokens` at any value, so
    its window cannot be probed: keep `context_window` at or under the provider's listed window.
    A reasoning model that thinks past even its larger room is the "reply was cut" warning, and
    the window stays unchecked: check it once with the model's thinking off (`request_extra`),
    then turn thinking back on.
  - The probe costs one prompt of nearly the whole window per chat model on every probing run:
    `corelata doctor` without `--no-probe` and Settings' "Run a full check". On a paid host that
    lists no window (OpenAI directly, Azure) each of those is paid for. Two keys that send the
    same model id with the same window and reply room share one probe.
  - OpenRouter's "middle-out" transform drops the middle of a prompt too long for the endpoint
    it routes to, without an error, and is on by default for endpoints with a small window. The
    doctor reads OpenRouter's `context_length` and does not probe it, so keep `context_window` at
    or under the window of every endpoint the model can be routed to.
  - A run checks the window only as a backstop (CRL-239). At delivery, every report run, check
    run and check of an edited report compares the size of each prompt its models answered with
    the prompt token count the server reported (the challenger's prompts are left out, since they
    change nothing in the report). A model is flagged when two or more of its
    prompts estimated at 2048 tokens or more (at 4 bytes a token) come back counted at the same
    cap: within 5 percent of that model's largest count and under half their estimate. A count
    the server does not report, or reports as zero, is left out. The report then lists `prompt
    cut by the model server: <model> counted ~<count> tokens on <n> prompts of <estimate>+
    tokens; raise the server's context length` under "Stages incomplete at delivery", cut to 200
    characters. The review screen says "The model server cut the prompts sent to <model>, so it
    read only part of the sources.", the report is not clean, and `corelata run` exits 3. Fix the
    server's window as above, or lower `context_window`, then run the report again. The line
    fires only when the server's window is roughly 3.5 times or more smaller than the configured
    one: run prompts are sized at 2.5 bytes a token, so a window about half the configured one
    cuts prompts without raising it, and the doctor's `model <key> context window` line is the
    check for that case. Sources mostly in a script that takes more bytes a token (Cyrillic,
    Arabic, CJK) can raise the line on a server that cut nothing; a passing doctor `context
    window` line settles it.

### Models and roles

```yaml
models:
  strong:
    backend: local
    name: Qwen/Qwen3-32B
    context_window: 32768
    structured_output: json_schema
    max_output_tokens: 8192
    temperature: 0.2
roles:
  gate:     { model: strong }
  writer:   { model: strong }
  conveyor: { model: strong }
  auditor:  { model: strong }
```

- The key under `models` (`strong`) is what roles refer to. `name` is the model id exactly as the
  server lists it; it defaults to the key.
- `context_window` is the model's window in tokens (at least 2048); Corelata splits sources to fit.
  It must not be larger than the window the server really gives the model ("Model servers",
  context windows): `corelata doctor` checks it.
- `structured_output` is `json_schema` (the server enforces the schema: vLLM, Ollama, TGI),
  `json_object` (the server guarantees JSON, the schema is described in the request after the input)
  or `none` (plain text; Corelata extracts the JSON). Use the strongest the server supports. With
  `json_schema` the schemas are sent in the strict form every OpenAI-compatible server accepts (all
  properties required, no extra keys). OpenAI-family servers cap enum size at 1,000 values and
  15,000 characters. The audit schema caps its unit-id enum at 200 values (`ENUM_LIMIT`), under the
  provider cap of 1,000. The writer and conveyor send a per-call schema whose `evidence` items are
  the run's unit ids but parse the reply as the canonical report, so a `json_schema` server cannot
  generate a bad ref and every other server gets the ref error in the same repair message as the
  other validator errors.
- With `json_schema` the server also enforces the auditor's shape: every rule id exactly once, only
  the verdicts the rule allows, only unit ids the draft cites. With `json_object` or `none` the same
  schema is spelled out after the input and Corelata checks the reply itself, so a small model needs
  its repair turn more often. If you override prompts (`prompts_dir`), an `auditor` override must
  return `findings` as an object keyed by rule id, as the built-in `auditor/v8.j2` does; an override
  that still returns a list fails every audit.
- `max_output_tokens` is unset by default (the server decides); `temperature` defaults to 0.2.
- `request_extra` (CRL-140) is a mapping of keys added to every request body for that model,
  exactly as written: a server's own options, which Corelata does not know. The common one turns
  a reasoning model's thinking off, for Qwen3 on vLLM or SGLang
  `chat_template_kwargs: { enable_thinking: false }`; other servers name theirs differently
  (`reasoning_effort: low` for gpt-oss and OpenAI-family servers). The keys Corelata sets itself
  are refused when the config loads, each with the setting to use instead: `model` (`name`),
  `messages`, `response_format` (`structured_output`), `temperature`, `max_tokens`
  (`max_output_tokens`) and `stream` and `stream_options` (`backends.<name>.stream`), and with
  them `n`, `tools`, `tool_choice`, `functions` and `function_call`, since Corelata reads the
  text of one choice only. Values must be plain JSON (strings, numbers, booleans, lists and mappings; quote
  a date). `corelata doctor` sends them too. They shape the output, so they are part of the
  config hash; never put a key or other secret here (use `api_key_env`), since the config is
  stored with every run.
- Reasoning models (Qwen3, DeepSeek-R1, gpt-oss) think before they answer. A server with a
  reasoning parser returns the thinking beside the answer (`reasoning`, or `reasoning_content`
  on older vLLM and DeepSeek's API); one without returns it in the answer as a leading
  `<think>...</think>` block, which Corelata skips before reading the JSON, so it costs no
  repair turn. `store_reasoning: true` keeps the thinking with each call in the run's
  `trace.json` (`llm_calls[].reasoning`), at most `reasoning_max_chars` characters of it
  (default 20000); it is off by default and needs `audit.store_llm_io` on as well. Neither
  setting changes the config hash. Reasoning spends output tokens: leave `max_output_tokens`
  unset or generous. A structured-output mode may stop a server from reasoning at all,
  depending on its version and flags: `corelata doctor` says, on each model's line,
  "reasoning: present under json_schema" or "absent" (the mode named is the model's own),
  read from the reply to its GateVerdict probe (for a `none` model, its test completion); a
  line that fails, or a `none` model whose test completion was cut at its 50 tokens (as a
  reasoning model's often is), says nothing about reasoning.
- The four roles: `gate` decides whether the sources can support the value statement at all,
  `writer` drafts the assessment, `conveyor` revises it to fix what the audit found, and `auditor`
  checks the draft against the standards. Use a model from a different family for the `auditor`
  when you have one: a model that checks its own work shares its blind spots. An optional fifth,
  `structurer`, maps a finished report onto the report schema for a check ("Checking an existing
  report", section 7); without it the writer's model does that.
- `verifier` (CRL-145, optional, off by default) checks claim by claim whether the passages a claim
  cites support it. Quotes (`pipeline.evidence_quotes`) prove a quoted span is in its passage, not
  that it supports the claim, and the auditor gives one verdict per rule for the whole report, so
  one unsupported claim can hide inside a pass. With `roles.verifier: { model: <key> }` every run,
  after the draft is edited for the reader, makes one small call per claim that cites a passage (the
  claim and its cited passages, with their quotes) and gets back `supported`, `partly` or
  `not_supported` with a one-line reason. Any chat model works: the schema is an enum and a string,
  which every OpenAI-compatible server can enforce. A `not_supported` claim fails `icd203.tc.8` as
  an engine check naming the claim, routed to the writer like the other engine checks, so it takes a
  revision; `partly` fails nothing. The review screen's Claims tab shows each claim's verdict, the
  selected claim's reason, and a filter to the claims not fully supported. When the verifier still
  fails after its retry, the run goes on, the draft is audited without verdicts and the report lists
  "verification incomplete" under "Stages incomplete at delivery". Unset, nothing is sent and runs,
  prompts and the config hash are exactly as before. It costs one call per claim per revision round,
  made together up to the verifier server's `max_concurrency` at a time (CRL-228); a small fast
  model is enough. `corelata doctor` probes its schema on its own line, "model <key> verifier
  schema". A dedicated checker model such as Bespoke-MiniCheck is your own choice to serve and name
  here; Corelata ships none (MiniCheck's licence is non-commercial), and it is asked through the
  same chat prompt as any other model.
- `challenger` (CRL-280, optional, off by default) argues against the report's key judgments, for
  the person who reviews it. With `roles.challenger: { model: <key> }` every run, after the last
  audit, makes one call per key judgment with the judgment, the claims it rests on, the passages
  they cite and further passages of the run's own sources (by the ranker's scores when
  `roles.ranker` is set, else by the words they share with the judgment), up to
  `pipeline.gate_unit_budget_tokens` and to what the challenger model's `context_window` leaves.
  It gets back a counter-case and the words of the passages it rests on, or none when the model
  found no ground for one. The engine checks every quote against its passage whatever
  `pipeline.evidence_quotes` says, and a quote that is not there, or that is itself text a
  passage was flagged for as an instruction to an AI system ("Instructions in sources"), goes
  back once for repair. It is read-only and advisory: no finding, no revision, and a call that
  fails is recorded for its judgment without failing or degrading the run. The report is delivered
  after the challenger ends, so a challenger server that is down delays it by each call's retries.
  The review screen's
  Process tab shows the result under "Counter-cases to the key judgments" (`corelata trace`
  prints the same), and a profile can add it to the renders (`format.challenge_annex`,
  "Standards packs"). The calls are sent side by side up to the backend's `max_concurrency`. Use a model from a different family
  from the writer's when you have one. `corelata doctor` probes its schema on its own line,
  "model <key> challenger schema", and warns on a `challenger role` line when it is the writer's
  model. A check of a finished report has no challenger. Unset, nothing is sent and runs, prompts
  and the config hash are exactly as before. A `prompts_dir` override goes in
  `prompts/challenger/v<N>.j2` and must return `{"counter_case": ..., "quotes": [{"ref": ...,
  "text": ...}]}`.
- `ranker` (CRL-171, optional, off by default) chooses which passages the models read in full.
  Without it the gate reads the passages that share the most words with the value statement
  first, up to `pipeline.gate_unit_budget_tokens`, and the writer knows a long (digested) source
  only from its digest, so a passage that says the same thing in other words can be missed. Point
  `roles.ranker: { model: <key> }` at a model your own embeddings or rerank server serves, with
  `kind: embeddings` (`POST <base_url>/embeddings`, the OpenAI shape: vLLM, llama.cpp
  `--embeddings`, TEI's OpenAI route) or `kind: rerank` (`POST <base_url>/rerank`, the Cohere
  shape `{model, query, documents, top_n}` to `{results: [{index, relevance_score}]}`: vLLM, and
  llama.cpp started with `--reranking`, which answers `/v1/rerank` as well as `/reranking`).
  Every other role needs a `kind: chat` model (the default); every command that loads the
  config refuses a mix-up. Each run then scores every passage of its own sources against the
  value statement once, after reading the sources (embeddings: the cosine of the statement's
  vector and the passage's; rerank: the server's score), in requests of
  `pipeline.ranking.batch_units` passages (32) sent side by side up to the backend's
  `max_concurrency`, with the backend's `timeout_s`, key and the `retry` policy as for any call,
  and the model's `request_extra` in each body. A passage longer than the model's
  `context_window` is scored on its beginning. The gate then reads the highest scored first (the
  same budget cut), and beside each digest the writer reads that source's highest scored
  passages in full, up to `pipeline.ranking.writer_budget_tokens` (4000; 0 adds none), so it
  can cite them and, with `evidence_quotes: required`, quote them as it quotes any passage it
  read in full. That budget comes on top of `writer_unit_budget_tokens` in the writer's
  window. Only the run's own passages are scored and nothing is kept: it is no search over your
  holdings. When the ranker fails or times out after the retries, the run scores the passages
  by a BM25-style weighting of the statement's words instead, delivers as usual, and the report
  lists "ranker unavailable, passages chosen by lexical weighting" under "Stages incomplete at
  delivery". Unset, nothing is sent and runs, prompts and the config hash are exactly as before.
  The review screen's Process tab shows "Passages chosen by <model>" with each passage's rank
  and score (`corelata trace` prints the same); `corelata doctor` sends the ranker's model one
  small embeddings or rerank call in place of the test completion. Set the ranker's backend
  `timeout_s` low (10 to 30 seconds): a ranker that hangs delays every run until the retries
  give up. Embeddings and rerank replies never stream: on a backend with `stream: true` (CRL-148)
  the ranker's calls are sent without `stream`, `timeout_s` bounds each whole reply as on a
  backend that does not stream, and `total_timeout_s` does not apply to them.

  ```yaml
  backends:
    rank: { base_url: http://reranker:8000/v1, timeout_s: 20 }
  models:
    ranker: { backend: rank, name: BAAI/bge-reranker-v2-m3, kind: rerank, context_window: 8192 }
  roles:
    ranker: { model: ranker }
  pipeline:
    ranking: { writer_budget_tokens: 4000, batch_units: 32 }
  ```

  To see what it changes on your models, run the real scenario set with and without it:
  `corelata bench --scenarios real --only paraphrased-evidence --only
  long-source-buried-figure`, then the same with `--without-ranker`; each scenario names the
  passage the report should cite (`cited_units`) and the gate verdict it should reach.

### Standards packs

A pack is the standard a report is held to. `config/packs/` is yours; `install.sh` puts the base
pack there once and never touches it again.

```
config/packs/icd203-base/
  pack.yaml             name, version, description
  rules/<id>.yaml       one rule per file, e.g. icd203.as.1.yaml
  template.yaml         section order, key-judgment limits, word limit
  lexicon.yaml          likelihood terms, confidence definitions, source descriptors, markings,
                        source access terms
  profiles/<team>.yaml  an overlay for one team (optional)
```

- A **rule** has an `id` (lowercase, dot-separated), `title`, `text`, `source`, a `severity`
  (`blocking`, `major` or `minor`), a `checkability` (`verifiable`: the auditor can check it
  against the text; or `advisory`: a judgment call), `applies_to` (which of `writer`, `conveyor`,
  `auditor` see it), `evidence_required` (what the auditor should look for) and `route_to`
  (`writer` or `conveyor`: who fixes a finding). An optional `with_prior_reports` block
  (`checkability`, `evidence_required`) marks a rule that judges a report against the project's
  earlier accepted reports (`icd203.tc.7` in the base pack): a run that read some uses the
  block's two fields instead, a run in a project with none records the rule `not_applicable`
  (initial coverage), and a run that reads none (`pipeline.prior_judgments.max_reports: 0`) uses
  the rule as written. A profile `override` of `checkability` or `evidence_required` changes
  the rule as written only; while the block is there, a run that read earlier reports uses the
  block. To change the block itself, the override gives `with_prior_reports`: a whole block
  (`checkability` and `evidence_required`) sets it on the rule, replacing the pack's, and
  `false` clears it, so the rule is read as written whatever the run read; leave it out to keep
  the pack's. `corelata pack validate` refuses anything else.
- A **profile** adapts the pack for a team without editing the pack: `extends` names the pack,
  `rules` can `add`, `disable` or `override` (severity, checkability, route_to, text,
  evidence_required, with_prior_reports, engine_check) rules by id, `template` tightens the template, `tone` is guidance for the
  writer, `lexicon` adds handling markings and source descriptors, and `format.docx_reference`
  names a Word file whose styles the DOCX export uses. Put that file next to the profile
  (`profiles/team-east.docx`) and name it relative to the pack directory
  (`docx_reference: profiles/team-east.docx`); a file that is not a readable .docx is refused when
  the pack loads.
- **How a report was produced, and what review requires (CRL-139).** Profile settings, all
  off by default; a profile without them resolves, hashes and renders exactly as before:

  ```yaml
  # profiles/team-east.yaml
  name: team-east
  extends: icd203-base
  format:
    production_statement: true          # end every render with "How this report was produced"
    likelihood_probe: true              # and add the likelihood probe's line to it (CRL-146)
    challenge_annex: true               # append the challenger's counter-cases (CRL-280)
  review:
    require_key_judgments_checked: true # Accept only once the key judgments' claims are checked
  ```

  `format.production_statement: true` ends the Markdown, HTML and Word renders with a section
  "How this report was produced": the model each role used, the standards pack with its version,
  the profile and the pack hash, the audit result (findings open at delivery, stages incomplete)
  and "N of M claims checked by <reviewer>"; with `format.likelihood_probe: true` too, a run that
  ran the likelihood probe (`pipeline.likelihood_probe`) adds "Likelihood probe (advisory): ...;
  N of M key judgments flagged as unstable." The download is re-rendered once reviewers have
  marked claims, so it counts the marks made since the report was written.
  `format.challenge_annex: true` appends an annex, "Counter-cases to the key judgments", to the
  Markdown, HTML, Word and PDF renders of a run that had a challenger (`roles.challenger`). It
  names the challenger's model, says that it is a model's argument and not part of the
  assessment, and lists each key judgment's counter-case with the passages it quotes. In the PDF a
  character of the annex that its fonts lack is shown as □, with a line that says so. The report
  itself (`report.json`) and the "How this report was produced" section do not change; without the
  setting the renders are the same whether a challenger ran or not.
  `review.require_key_judgments_checked: true` makes **Accept** (and `corelata review --accept`)
  refuse, naming the claims, until every claim a key judgment rests on is marked checked and no
  claim of the report is marked disputed. Without it Accept works as it always has, marks or not.
- **Figures and dates in claims (CRL-212).** The engine reads every number (with its percent and
  magnitude words), date and year in each claim and looks for it in the claim's evidence: its
  quotes, and the full text of each cited unit it does not quote. "14,800", "14.8 thousand", "14.8k"
  and "14 800" are one figure, as are "11 percent" and "11%", "5 bn" and "5 billion", ".5" and
  "0.5", "300km" and "300 km", and "2 May 2026", "May 2, 2026" and "2026-05-02" (CRL-289). In the
  evidence, "14.800" is read both as 14.8 and as 14,800, and spelled-out numbers count too
  ("Thirty-five trucks", "two million people", "a dozen drones", "two hundred and five"). A month
  the evidence names without its year matches when the year is anywhere in the cited sources or
  their date, and "about 15,000" or "more than 14,000" accepts what the hedge allows. Without a
  hedge, "10 million" keeps both its digits, so it matches 10.4 million but not 14 million
  (CRL-222). Full-width digits ("１４，８００") read as their ASCII forms, and a year after "mid-",
  "pre-", "post-", "early-", "late-" or "end-" ("mid-2025") is checked like any other. Ordinals,
  section and table numbers, unit refs (`src2/u14`), claim ids, rule ids, times, and dates and
  versions written with dots ("12.05.2026", "1.2.3") are not read, nor is a number of two digits or
  fewer after "source", "report", "claim" or "figure" used as a label ("source 2", "the latest
  report 3"); after a subject the word is a verb and its number is read ("they report 12 deaths",
  "they didn't report 12", "officials again claim 40"; CRL-261). A figure found nowhere is recorded
  on the delivered report (`metadata.figures`, `docs/trace-format.md`) and shown on the review
  screen's Claims tab as "Figure not in cited evidence". One that the claim's quotes leave out but
  the full text of a passage it cites gives is shown as "Figure outside the quoted words" instead
  (CRL-326): the passage has it, and the quote doesn't cover it, or miscopies it. The whole passage
  is read as loosely as any other evidence, so a hedged figure ("more than 500") can be said to be
  in it on the strength of another number there. By default that is all: a note for the reviewer.
  A profile makes it a failure:

  ```yaml
  figure_check: fail   # default flag; left out of the pack's hash while flag
  ```

  With `fail` each figure of either kind fails `icd203.tc.8` as an engine check routed to the
  writer, which is told to quote the text that gives a figure outside the quoted words as well, so
  the draft goes back for a revision as for any engine finding, at most `pipeline.max_iterations`
  times; a check run (CRL-94, CRL-168) has no writer and delivers the report with `icd203.tc.8`
  open. Three kinds of figure are only ever worded softly and never fail a rule: those of a
  `judgment` claim (estimates), those of an `assumption` claim (its own premise, CRL-221), and a
  figure the claim works out from two figures of its evidence (a sum, difference, ratio as a
  percent or percent change, at the precision the claim writes it). The writer marks every
  claim it writes `derived: true` or `false` (CRL-232): it answers whether the claim states a
  figure it worked out. A claim marked `true` has its figure
  taken as worked out only when the arithmetic checks out, and one marked `false` never does, so
  under `fail` a wrong figure that happens to equal a sum of the evidence still fails. A claim
  with no marker (a run from before it, a check run's claims, a sentence the analyst edited) is
  read by its wording instead, as worked out when it says so with a word such as "fewer",
  "rose", "total" or "percent". An assumption claim's figures are still recorded and shown to the
  reviewer like any other. A profile that disables `icd203.tc.8` or lowers it below major records
  the figures without sending the draft back.
- **Sources that repeat each other (CRL-277).** At the start of a report run with two sources or
  more, the engine compares the sources' passages, with no model call: two outlets that print one
  wire story, or a paragraph quoted whole in another source, are one source read twice (circular
  reporting). A passage is a unit of 8 words or more (hidden units are skipped); two passages match
  when at least half of the shorter one's 4-word sequences are in the other, so light edits still
  match; and two sources overlap when matching passages make up at least 30% of the smaller one.
  Sources joined by overlaps, directly or through each other, form an overlap group. The trace
  records the groups (the `overlap` stage, `docs/trace-format.md`), the review screen's Sources tab
  says "shares 3 passages with reprint.txt (src2)" (`corelata trace`: "shares 3 passages with src2
  (reprint.txt)"), and the gate, the writer and the auditor are told which sources overlap, so the
  source summary can say so. A key judgment at high confidence whose claims cite two or more
  sources, all of one group, fails `icd206.src.1` as an engine check. A profile sets how hard:

  ```yaml
  overlap_check: warn   # default; off | warn | fail; left out of the pack's hash while warn
  ```

  `warn` fails the rule at minor: the Audit tab shows it and the draft is not sent back. `fail`
  fails it at the rule's severity (major in the base pack), routed to the writer, which lowers
  the confidence or rests the judgment on a source outside the group. `off` makes no finding
  (the models are still told about the groups). A pack without `icd206.src.1` gets no finding;
  under `fail` the report's degradations name the judgment instead. The check compares at most
  20,000 passages in all: past that each source's first share is compared and a degradation
  line says so. A check run (CRL-94) has no overlap check, as it audits a report written
  elsewhere; a check of an edited report (CRL-168) checks the edited key judgments against the
  delivered run's overlap groups.
- **The documents' language, author and subject (CRL-172).** Three more `format` settings, left
  out of the pack's hash at their defaults:

  ```yaml
  format:
    language: en-GB            # BCP 47 tag; default en
    author: J2 Analysis Cell   # default none
    subject: Black Sea ports   # default none
  ```

  `language` is the language the HTML, PDF and Word files declare (screen readers pick their
  voice from it); in the Word file a language other than `en` also becomes the default
  proofing language, while `en` keeps the reference document's own English variant. `author`
  and `subject` become the PDF's and the Word file's document properties; the Word file's author
  is otherwise left empty.
- **How sources are cited, and how they were processed (CRL-278).** One more `format` setting
  chooses how the Markdown, HTML, PDF and Word files write each source in the Sources section; at its default it is left
  out of the pack's hash and the lines read as they always have:

  ```yaml
  format:
    citation_style: ics206-01   # default: default
  ```

  `ics206-01` follows the layout of ICS 206-01: elements separated by pipes, the source descriptor
  last.

  ```
  UNCLASSIFIED | Source Type: VTT | Title: call.vtt | Originator: Varna Port Authority | Date of Information: 2026-08-10 | File SHA-256: <64 characters> | Source Descriptor: open-source report; access: direct; Recorded at the briefing.; Processing: transcript; transcribed with Whisper large-v3
  ```

  The first element is the source's handling marking, when one is stated. An element with no value is
  left out, the SHA-256 of the uploaded file is given in full, and a `|` or a line break inside a
  value becomes a space. The setting changes the layout only: what the elements say is still for
  the analyst and the reviewer to check.

  "Processing" says how the source's text was made. Corelata writes it from its own records, never
  from a model: the text recovered by OCR with the engine and languages, a Coglossa translation or
  its guide with the version, run and models, or a transcript (`.vtt`, `.srt`), whose tool the
  file does not name. What the analyst states ("What the analyst knows about a source") follows
  it. The default style adds only what the analyst stated.

  A pack or profile can also check that every source read by OCR, transcribed or translated has a
  processing statement naming the tool, with an `engine_check` on a rule:

  ```yaml
  rules:
    add:
      - id: team.processing.1
        title: Processing stated
        text: Each source that a tool transcribed, translated or read has a statement naming the tool.
        severity: minor            # the only severity this check accepts
        checkability: verifiable
        applies_to: [auditor]
        evidence_required: None. Corelata checks this from the run's sources; answer pass.
        route_to: writer
        engine_check: {kind: processing_statement}
  ```

  The auditor is asked about every rule but is never shown how a source was processed, so
  `evidence_required` tells it to leave this one to Corelata.

  Corelata names the tool itself for OCR and Coglossa, so in practice the check fails for a
  transcript whose processing nobody stated. The rule must be `minor`, because the writer cannot
  fix what it finds: the draft is not sent back and the run is not refused. **A failure is not in
  the delivered report**, whose findings appendix lists only blocking and major findings; it shows
  on the review screen's Audit tab and in the trace. State the processing on the source and start a
  new run to clear it. A check of an edited report reads what was stated for the run that delivered
  it; a check of any other report skips this check.
- **Sourcing (ICD 206).** A lexicon with a `source_access` list (the base pack's is `direct`,
  `indirect`, `unknown`) has every source entry carry its date of information, its originator
  and its access, one of those terms; a template whose `section_order` lists `source_summary`
  has the report carry a source summary statement (the source base's strengths and weaknesses,
  the sources the key judgments depend on most, which sources corroborate and which conflict).
  Every render numbers the sources and cites them by superscript number. A profile turns either
  off with `template: {source_details: false}` or `template: {source_summary: false}`. The
  writer reads a date and an author or publisher from an HTML page's `<meta>` elements and a
  Word file's properties as hints, and a Coglossa export's note names its reliability tier (the
  lowest tier among its scored spans), which the review screen's Sources tab shows too.
- **Uncertainty wording (ICD 203).** A lexicon with `likelihood_alternates`,
  `unlisted_probability_words` or `confidence_phrases` has the engine check every key judgment
  and judgment claim: a confidence phrase in the same sentence as a likelihood ("we assess with
  high confidence that it is likely"), a word from another row of the ICD 203 table or none
  ("probably", "perhaps"), or a claim whose text does not use its own likelihood term fails
  `icd203.tc.2` as an engine finding (`engine check: c3 uses probability wording outside the
  lexicon ('probable')`), and the writer revises. Matching ignores case and takes whole words, so
  "unlikely" is not "likely"; a term also matches its adverb ("almost certainly"). The base
  pack's lists come from the ICD 203 table; edit them in `lexicon.yaml`. A profile that mixes rows
  on purpose (ICD 203 then asks for a disclaimer) relaxes the check by disabling `icd203.tc.2` or
  overriding its severity to `minor`. The model is not sent these lists.
- **Key assumptions and indicators (ICD 203).** A template whose `section_order` lists
  `assumptions` has the writer state each claim of kind `assumption` once more under "Key
  assumptions", with what changes if it proves wrong (`if_wrong`) and the key judgments that rest
  on it; one that lists `indicators` has it tie each indicator to the key judgment or alternative
  it would move, under "Indicators". Put them where the reader should meet them, for example
  before `gaps_and_indicators`:

  ```yaml
  section_order: [title, handling_marking, key_judgments, scope_note, sources, source_summary,
                  analysis, alternatives, assumptions, indicators, gaps_and_indicators]
  ```

  The engine then fails `icd203.tc.3` for an assumption claim with no entry or an empty
  `if_wrong`, and `icd203.tc.4` for a key judgment below high confidence that no indicator would
  move, as engine findings the writer revises (`engine check: key judgment 1 (moderate
  confidence) has no indicator that would move it`). The base pack does not list them, and a
  pack without them runs, prompts and renders exactly as before; installed packs are never
  overwritten on upgrade, so add them to your own `template.yaml`. A check run (`corelata
  check`) is not held to them: a report someone else wrote has no such entries to map.
- **Hypotheses matrix (ICD 203).** A template whose `section_order` lists `hypotheses_matrix`
  has the writer weigh the main judgment (the first key judgment) and each alternative against
  the claims: for each, the claims consistent with it and those inconsistent with it, and for an
  alternative that no claim tells apart from the main judgment, the flag
  `no_discriminating_evidence`. The review screen then has a Hypotheses tab: one row per claim
  and one column per hypothesis, each cell "Consistent", "Inconsistent" or "Not assessed". The
  Markdown, HTML and Word renders do not show the matrix, so where the section stands in the
  order does not matter:

  ```yaml
  section_order: [title, handling_marking, key_judgments, scope_note, sources, source_summary,
                  analysis, alternatives, hypotheses_matrix, gaps_and_indicators]
  ```

  A claim id that names no claim is sent back to the writer to repair before the draft is
  accepted, and the engine fails `icd203.tc.4` for an alternative with no inconsistent claim and
  no flag (`engine check: alternative 1 (...) has no inconsistent claim and is not flagged as
  having no discriminating evidence`). The base pack does not list it, and a pack without it
  runs, prompts and renders exactly as before; add it to your own `template.yaml`. A check run is
  not held to it.
- **Exact checks on a rule (CRL-217).** A `verifiable` rule may carry an `engine_check`: a test
  the engine runs on every draft, whatever the auditor said. When it finds a problem, the rule
  fails with its own severity and `route_to`, as an engine finding (`engine check: key judgment
  2 uses 'clearly' in "..."`), just as the engine's own checks fail theirs. The check is never
  shown to a model. An `advisory` rule cannot carry one, nor can a rule whose
  `with_prior_reports` block is advisory, since such a rule is never failed; `corelata pack
  validate` refuses it. A profile's `override` can give a rule a whole check, or clear the
  pack's with `engine_check: false`. A check run applies the checks too, and when an analyst
  edits a delivered report the engine checks the edited text again.

  ```yaml
  # rules/team.style.1.yaml (the rule's other fields as usual)
  engine_check:
    kind: forbidden_terms
    scope: report
    terms: [clearly, obviously, "it goes without saying"]
    fix: Remove the words named and say what the evidence shows.   # optional
  ```

  There are six kinds. Five read the report:

  - `forbidden_terms` (`terms`): no sentence in the scope uses any of the terms.
  - `required_terms` (`terms`): each key judgment, each section with the heading, or the report
    as a whole uses every one of the terms.
  - `pattern` (`pattern`, and `case_sensitive: true` if case matters): no sentence in the scope
    matches the pattern.
  - `max_sentence_words` (`max`): no sentence in the scope has more than `max` words.
  - `section_required`: the analysis has a section with the scope's heading, and it has text.
    Its scope must be a section.

  The sixth, `processing_statement`, reads the run's sources instead and takes no `scope`: every
  source read by OCR, transcribed or translated has a processing statement naming the tool. Its rule
  must be `minor`, and a check of a report Corelata did not deliver skips it ("How sources are
  cited, and how they were processed", above).

  For the other five, the `scope` is `key_judgments` (each key judgment), `report` (the title, key judgments, scope
  note, analysis, alternatives, gaps and indicators, and the source summary, key assumptions and
  indicators when the report has them; not the claims) or `{section: Outlook}` (each analysis
  section with that heading, ignoring case and spacing). Terms match whole words, ignoring case
  and treating any run of spaces as one, so "likely" does not match "unlikely" and "clear"
  does not match "clearly". `fix` is what the finding recommends; each kind has its own wording
  when it is left out.

  A `pattern` is a regular expression from a limited set, so that no pattern can make a check
  slow: at most 200 characters long, made of literal characters, `.`, character classes (`[a-z]`,
  `[^0-9]`), `\d`, `\w`, `\s` and their capitals, `\b`, `^`, `$`, a backslash before
  punctuation, `(?:...)` groups, `|`, and the repeats `?`, `{m}` and `{m,n}` with `n` at
  most 50. Anything else is refused, including `*`, `+`, `{m,}`, capturing groups,
  backreferences, lookarounds and inline flags, and so is a pattern that could match the same
  text in more than 10,000 ways or would take too many steps; `corelata pack validate` says
  why. Write `\w{1,50}` where you would write `\w+`. A pattern is matched sentence by sentence
  and reads at most the first 5,000 characters of each sentence. When a sentence of the
  delivered report is longer and the pattern found nothing in what it read, the report is delivered
  `findings_open` with "pattern check cut short", the rule and where the sentence is, under
  "Stages incomplete at delivery" (`docs/trace-format.md`).

  `docs/examples/phia/README.md`, a worked example of a whole pack written for another
  standard (the UK PHIA standards), says how a pack's own checks relate to the engine's built-in
  ones ("Writing your own pack", below). It is in the source repository, not in the release
  bundle.
- `draft: true` marks a profile that is still under review. A run cannot use a draft profile;
  remove the flag when the team has approved it.
- `standards.default_pack` (default `icd203-base`) and `standards.default_profile` choose what a
  run uses when the analyst picks nothing.

A pack edit needs no restart. The API re-reads the pack list when a file under `config/packs/`
changes and checks for changes at most once a second, so the API sees an edit within a second; a
project page that is already open keeps the list it loaded, and opening it again after a
minute, or reloading, shows the edit; the resolved pack is read from disk on each request. A run
loads and snapshots its pack when it is started, so an edit applies to the next run; runs already
started keep the pack they began with. A pack directory may be a symbolic link to a directory
elsewhere, and edits inside it are seen the same way; the link's target must be inside what is
mounted into the containers (a link to a host path outside `config/` is broken inside them). Every
file under the pack directories is checked, through links too, so keep only pack files there.
Check your edits
first:

```sh
docker compose exec api corelata pack validate /etc/corelata/packs/icd203-base
docker compose exec api corelata pack show icd203-base --profile team-east \
  --packs-dir /etc/corelata/packs
```

`validate` lists errors and warnings (a draft profile is a warning); `show` prints the resolved
pack, which is what a run snapshots into its trace.

**Testing the rules with your own model.** A rule can carry `examples`: a short report excerpt and
the verdict the rule should get on it. `corelata pack test` sends each one to the model you
configured as `roles.auditor`, with the prompt, the schema and the whole pack a run's audit uses,
and reports how often the answers match. Use it after you edit a rule or change the auditor's model.

```yaml
examples:
  - expect: pass                     # or fail, or not_applicable
    note: The key judgment's claim cites the passage that supports it.
    passages:                        # optional: what the claims cite
      - ref: src1/u1
        text: The council approved the tram extension on 9 April 2026.
    report:                          # any fields of the report; the rest are empty
      key_judgments:
        - text: The tram extension is likely to be built.
          confidence: moderate
          claim_ids: [c1]
      claims:
        - id: c1
          text: The council approved the tram extension on 9 April 2026.
          kind: fact
          evidence: [src1/u1]
```

`report` takes the fields of `report.json`, spelled the same way. `value_statement` gives the
analyst's statement to a rule that judges relevance. `note` is for whoever reads the pack and is
never sent. `pack validate` names an example with an unknown field, a claim or passage that does
not exist, or a verdict its rule cannot get (an advisory rule is never passed or failed). Examples
are read by `validate` and `test` only: they are in no run's prompts or trace, and adding one leaves
the pack hash as it was, so `pack diff` does not list them.

```sh
docker compose exec api corelata pack test icd203-base --profile team-east --repeat 3
```

It first prints how many audits it will ask for: one per example and repeat, each as large as a
short report's audit. `--repeat` asks every example that many times, and the table counts the
examples whose repeats did not all give one answer; `--concurrency` runs several at once; `--json`
prints the same numbers. A rule meets the floor when at least 80% of its answers match (`--floor`,
0 to 1). A reply that is still unusable after its repair turn counts as an answer that does not
match. The command exits 0 when every tested rule meets the floor, 3 when one does not, and 1 when
it could not run: a wrong configuration, a model server that fails, a reply cut off at its length
limit (raise the auditor model's `max_output_tokens`), or a pack with no examples.

Three limits to read the numbers by. They score the auditor's own verdict; in a run the engine's
checks can also fail a rule the auditor passed. A rule with an `engine_check` is tested with that
check alone, with no model call. And a rule is read as in a run with no earlier reports, so what
`with_prior_reports` changes is not tested. A few examples show that a model misreads a rule; they
do not show that it reads every report correctly.

The base pack has passing and failing examples for its 12 verifiable rules. A pack installed before
this version has none: copy the `examples` blocks from `config/packs.example/icd203-base/rules/`
into the rules you kept as they were.

**Drafting a profile from a team's reports.** Put three or more of the team's finished reports
(`.docx`, `.md`, `.txt`, `.pdf`, `.html`) in a directory inside the files volume, then:

```sh
docker compose cp team-east-reports api:/data/files/team-east-reports
docker compose exec api corelata profile extract \
  --from /data/files/team-east-reports \
  --out /data/files/team-east.yaml
docker compose cp api:/data/files/team-east.yaml config/packs/icd203-base/profiles/team-east.draft.yaml
```

The command needs `roles.profiler` in `config/corelata.yaml` (point it at your strongest model)
and writes a profile with `draft: true` whose header lists the model's observations. It writes to
the files volume because `config/` is mounted read-only inside the containers; the last line
copies the draft into the pack on the host. Rename it to `team-east.yaml` once reviewed; never
copy over a profile the team has approved. Review every line, then remove the `draft` flag.
`--extends` picks the pack (default `standards.default_pack`), `--name` the profile name
(default: the `--out` file's name without its extension), `--force` overwrites an existing file;
without it an existing profile is never touched. The command warns if the name is already a
profile of the pack, since copying the draft into `profiles/` under that name would replace the
team's approved one.

**Writing your own pack.** To replace the base pack rather than tune it with a profile, write a
pack of your own: a directory with `pack.yaml`, `template.yaml`, `lexicon.yaml` and one file per
rule under `rules/`, with no `extends` in `pack.yaml` (a pack that extends another inherits its
rules). `docs/examples/phia/` in the source repository is a worked example (CRL-173); it is
unsupported and not in the bundle. Its `phia-base` turns the UK PHIA Common Analytical
Standards and the PHIA Probability Yardstick (both published 24 March 2025 on gov.uk) into 14
rules. Each rule's `text` quotes the published standard and its `source` names the publication and
section. It keeps the base pack's `template.yaml`, so the report product is the same; only the
standards change.

The lexicon is where the two standards differ most. The Yardstick's seven ranges leave gaps between
them, which the `likelihood` bands may do, and one range has two accepted terms, "Likely or
Probable". A band lists the second as a synonym: `{ term: likely, low: 55, high: 75, synonyms:
[probable] }`. A claim records the band's term (`likely`); its text may say "likely", "probable" or
"probably", and the uncertainty wording check reads all three as that band. A term or synonym names
one band only. A lexicon without `synonyms` hashes as before. Put the other scales' terms you want
refused (for PHIA, ICD 203's "roughly even chance" and "very likely") in `likelihood_alternates`,
and leave `confidence_phrases` empty if your standard allows a confidence level and a likelihood in
one sentence.

Check the pack with `corelata pack validate <dir>`, try its rules' examples on your auditor with
`corelata pack test <dir>`, and compare it with the base pack with
`corelata pack diff icd203-base <dir>` (exit 3: they differ). Copy it into your packs directory and
set `standards.default_pack` to its name to run reports under it. Bench it with scenarios that name
its own rule ids; the shipped `real` set names ICD 203 ids. The engine's built-in checks (unsourced
claims, quotes, figures, uncertainty wording, assumptions and indicators, sources that repeat each
other) report on the base pack's rule ids (`icd203.tc.8`, `icd206.src.1`, `icd206.src.2`,
`icd203.tc.2`, `icd203.tc.3`, `icd203.tc.4`). A pack without those ids gets no engine finding for
them, and only the auditor holds a draft to those standards, unless the pack's own rules carry an
`engine_check` ("Exact checks on a rule", above).

### Pipeline

```yaml
pipeline:
  max_iterations: 2
  digest_threshold_tokens: 6000
  digest_chunk_tokens: 4000
  writer_unit_budget_tokens: 16000
  gate_unit_budget_tokens: 12000
  evidence_quotes: required
  quote_match_threshold: 1.0
  reuse_digests: true
  prior_judgments: { max_reports: 3, budget_tokens: 2000 }
  likelihood_probe: { samples: 0 }
```

- `max_iterations` (default 2, up to 10) bounds the audit loop: after the first draft the auditor
  checks it and the conveyor revises, up to this many times. The report is delivered either way;
  findings that remain open are marked as such. Revision rounds, under More options on the
  project page, starts at this value, and the analyst can change it for one run.
- Sources longer than `digest_threshold_tokens` are condensed into digests of at most
  `digest_chunk_tokens` per request before the writer sees them (the requests go to the writer's
  server up to its `max_concurrency` at a time); `writer_unit_budget_tokens` and
  `gate_unit_budget_tokens` limit how much full text the writer and the gate are given.
- `reuse_digests` (default `true`) keeps each part of a long source's digest in the database as soon
  as the model answers, and reads it instead of sending the same request again: a report after
  **Suggest value** or after a check of new sources, a returned report's rerun, a second report on
  the same source, and a run that was stopped and started over send only the parts that have no
  kept answer. This covers a project's own sources; nothing is shared between projects, and
  `corelata bench` and `corelata run` without `--project` keep and reuse nothing.
  - A kept part is used only when its request would be the same: the same passages, digest prompt
    (a `prompts_dir` override included), model name, backend and address, `structured_output`,
    `temperature`, `request_extra`, `digest_chunk_tokens` and `bytes_per_token`. Change one and the
    source is summarised again.
  - Corelata cannot see a change behind the same model name. After you swap the model a server
    serves under a name, or raise the server's context length, tick **Summarise the sources again**
    under More options on the project page, or add `--summarise-again` to
    `corelata run --project`: that report sends every part and replaces what was kept.
  - When a run or a suggestion finds that the server cut its prompts ("prompt cut by the model
    server", `docs/trace-format.md`), the parts that server summarised for it are deleted, not kept.
  - The Process tab, `corelata trace` and `trace.json` name each reused part: the run or suggestion
    that made it, when, and the model. Token usage counts only the calls the run itself made.
  - A kept part is text drawn from the source. It is stored with the project in Postgres, so
    backups carry it and `delete-source` and `delete-project` remove it. `false` keeps nothing new
    and reads nothing kept before; it does not delete what is stored.
- Raise the budgets when your models have a large context window and reports lose detail; lower
  them for a small window or a slow server. Keep them well inside `context_window`.
- `evidence_quotes` (`required`, `optional` or `off`) decides whether each claim quotes the words of
  its sources. With `required` (a new install starts with it from `config/corelata.example.yaml`,
  and the demo stack sets it too), the writer copies a passage of every unit a claim cites into the
  claim's `quotes` (units of a source the writer of the delivered draft read only as a digest
  excepted, CRL-264), and the engine checks each quote against the unit: a quote that is not there,
  or a cited unit left unquoted, fails `icd203.tc.8` (and `icd206.src.2` when a key judgment rests
  on the claim) as an engine finding such as `engine check: quote not found in src2/u14 (c3)`, and
  the writer revises as it does for an unsourced claim. The Claims tab then marks the quoted words
  inside each passage, the auditor reads each quote beside its passage, and the renders add a "Cited
  passages" appendix. `optional` checks the quotes a model gives without asking for one per unit;
  `off` is Corelata as it was before quotes, and is what a config without the key gets, so an
  upgraded install changes nothing until you add the line. Choose `optional` or `off` for a weak
  model that keeps paraphrasing inside its quotes: watch for runs that spend every revision on
  `quote not found` findings. The built-in `writer` (v2), `conveyor` (v2) and `auditor` (v3) prompts
  ask for, keep and read the quotes; with `off` they say what the previous versions said. A
  `prompts_dir` override of the writer must ask for `quotes` itself, or under `required` every claim
  fails with `no quote from …`. `corelata bench --scenarios real` includes a faithful-quote scenario
  (`quoted-customs-figures`) and a fabricated-quote one (`borrowed-quotation`) to try a model on.
- `quote_match_threshold` (0.5 to 1.0, default 1.0) is the share of a quote's words that must
  match a run of the unit's words in order. Case, whitespace, quote marks and other punctuation
  never count, so 1.0 is exact word for word. Lower it (0.9) only when sources are noisy, such as
  OCR'd scans: a lower threshold also lets a changed figure through.
- `prior_judgments` is the project's memory (ICD 203 asks a product to say how its judgments
  stand against previously published analysis, `icd203.tc.7`). It is off until you turn it on:
  a config without the key gets `max_reports: 0`, so an upgraded install changes nothing until
  you add the line (`engine/corelata.example.yaml` sets `max_reports: 3`; the stack's
  `config/corelata.example.yaml` does not yet). Once on, before drafting, a queued run
  reads the key judgments (text and confidence), title and acceptance date of the project's
  `max_reports` (up to 20) most recently accepted reports: completed runs whose review
  decision is **Accept**. Returned, gate-rejected and unreviewed runs, and other projects' runs,
  are never read. The writer then fills a "Changes from previous analysis" section (after the key
  judgments in every render): for each earlier judgment on its topic, whether the report is
  consistent with it or changes it, and why. The auditor reads the same judgments, and in the
  built-in pack `icd203.tc.7` becomes a checked rule (pass or fail, minor) through its
  `with_prior_reports` block; in a project with no accepted report it is `not_applicable`
  ("initial coverage"), recorded by the engine. `budget_tokens` (default 2000, at least 100)
  caps what those judgments take of the writer's input: the newest reports are kept while they
  fit, and the oldest are left out first. The budget comes on top of
  `writer_unit_budget_tokens`, and the auditor receives the same judgments, so on a server with a
  small context window lower one of them when you turn this on: a run in a project fails before
  any model call (`ingesting`) unless the two together are at most the writer's
  `context_window` less 2000. When a model still reports its context exceeded, the run halves
  this budget with the others (not below 100) and, if no draft is written yet, leaves out more
  of the oldest reports; the trace marks them left out. Earlier judgments are copied
  into the new run whatever handling marking their report carried: every report in a project
  should share one marking, or keep project memory off for that deployment. The trace (`prior_reports`) and the review screen's
  Process tab list the reports read and those left out. `max_reports: 0` (or no
  `prior_judgments` key) reads nothing: the
  run, its requests and its trace are what Corelata made before project memory, with
  `icd203.tc.7` attested as before. `corelata run` without `--project` has no
  project, so it never reads earlier reports; a bench scenario reads them only when it lists
  `prior_reports` (the synthetic set's `prior-report-compared` does). A pack copied before this release (the
  install never overwrites `config/packs/`) has no `with_prior_reports` block: the writer still
  reads the earlier judgments, and `icd203.tc.7` stays advisory; merge the block from
  `config/packs.example/icd203-base/rules/icd203.tc.7.yaml` to check it. The built-in `writer`
  (v3 and later) and `auditor` (v4 and later) prompts ask for and read them, and say what the
  versions before them said when a run read none; a `prompts_dir` override of either should mention
  `INPUT_JSON.prior_reports` and `changes_from_previous` itself.

  The same setting turns on **What does this change?** (CRL-317), so it is off by default too: with
  `max_reports` above 0, the page of a project that has an accepted report shows the button under
  **Accepted reports**. Select only the new sources and press it. A short job, like **Suggest
  value**, gives the `gate` role's model those sources with the key judgments, stated assumptions
  and indicators of the project's accepted reports (the same `max_reports`, `budget_tokens` and
  newest-first order as above), and lists each key judgment they support or contradict, or whose
  indicator they show, with the passages and one line of reason; or it says that nothing was found.
  Corelata checks that every report, judgment, indicator and passage named exists; the reading
  itself is the model's, so read the passages before acting on it. Hidden passages are never sent
  and suspect ones are flagged, as for every other call. When the sources are together over
  `gate_unit_budget_tokens`, the largest are digested first by the `writer` role's model, so none
  of their passages is left out. The check starts no report and changes
  none: an accepted report stays as it was accepted. The newest check that read a report also
  shows on its review screen, in the **New sources** tab. **Start an update** there, or on the
  project page, opens the new-report form with the earlier report's sources and the new ones
  selected; the report written from it keeps the check and its model calls in its trace
  (`change_check`) and shows it in its Process tab, unless a checked source was deselected, which
  the form says. In the API it is
  `POST /api/discoveries` with `"kind": "changes"`, then `change_check_id` on the
  new run. A `prompts_dir` can override its prompt, `changes`.
- `likelihood_probe` (CRL-146) shows how stable each key judgment's likelihood term ("likely",
  "roughly even chance", ...) is when it is re-estimated from the evidence alone. Language models
  are poorly calibrated on words of estimative probability, and the engine's wording check
  (`icd203.tc.2`) says only that a term is on the lexicon's row, not that the evidence warrants it.
  With `samples` above 0 (3 is typical; at most 10), after the last audit every key judgment is sent
  `samples` times, in independent calls to the auditor's model, as its text with every estimative
  word masked plus the passages its claims cite, and each call picks one of the lexicon's likelihood
  terms (the schema's enum is exactly those terms). The trace and the review screen's Process tab
  ("Likelihood stability") show the terms next to the writer's, and flag a judgment whose terms lie
  more than one row of the likelihood table apart. It is advisory only: no finding, no revision, and
  a failed call is recorded without failing or degrading the run. It costs `samples` calls per key
  judgment on the auditor's server, made together up to that server's `max_concurrency` at a time
  (CRL-228), at the auditor model's `temperature` (at a very low temperature the samples say little
  about stability). `0` (the default, and what a config without the key gets) is off: the run, its
  requests, its `config_hash` and its trace are what Corelata made before. A profile that wants the
  result in the renders sets `format.likelihood_probe: true` beside `format.production_statement:
  true`, which adds one line to "How this report was produced"; without it the renders are unchanged
  whether the probe ran or not. A `prompts_dir` override of the probe goes in
  `prompts/likelihood_probe/v<N>.j2` and must return `{"term": ...}`.

### Uploads and the API

```yaml
api: { max_upload_mb: 200, progress_poll_s: 1.0, render_cache_mb: 64 }   # also parse_slots, parse_wait_s
auth: { mode: none }
```

`max_upload_mb` is the size limit for one uploaded source (a reverse proxy in front must allow at
least as much, section 6). The API enforces it on the request body as well as on the file: a request
that announces more than the limit plus 64 KB for the form's own framing in its `Content-Length`
gets 413 before any of its body is read, and a request sent without a length (chunked), or with one
that understates the body, is counted as it is read and gets the same 413 once it passes that size.
Nothing past the limit is written to the API's temp disk, and the partly written temp file is
removed. A proxy's body limit is still worth keeping: it refuses an oversized upload before it
reaches the API at all. An upload's answer, and the project's source list, give each source's
`units`, its `hidden_units` (kept in the trace, never sent to a model) and its `notices`: what of
the file was not read, or was read on an assumption, each with a `code` (`formula_without_value`,
`attachments_not_read`, `parts_not_read`, `unreadable_characters`, `charset_assumed`,
`objects_not_read`, `text_parts_not_read`, `comments_not_read`), a `count` and the sentence the web app shows. For a DOCX or PPTX file,
`objects_not_read` counts pictures, charts, SmartArt diagrams, embedded objects, video, audio and
equations; `text_parts_not_read` (DOCX only) counts headers and footers with text other than page
numbers, footnotes, endnotes, text boxes, and the body text Word shows that is not read, such as
nested tables; `comments_not_read` counts comments and replies. Each notice names the kinds it
counts, at most five of them. A PDF's notices also count the tables read row by row
(`tables_found`) and those left as paragraphs (`tables_not_recognised`). `notices` is empty when there is nothing to tell and null for
a source uploaded before Corelata recorded them; its counts are exact either way. The project page
shows the sentences beside each source, and the review screen's Sources tab shows them under each
source of the report (**Upload notices**), so the reviewer sees what was not read too; a source
since removed from the project shows none there. The notices are
stored with the source's provenance under a key of their own that no run, trace or model sees;
rolling back to an older version would let it reach the writer's view of the source. `auth` is
explained in section 6.

`parse_slots` (default: one per CPU of the host) is how many uploads and Coglossa imports the
API reads at once, OCR included. They have threads of their own, so reports, the review screen and
the pack list answer as usual while large scans are read. The next upload waits for a slot for
`parse_wait_s` seconds (default 30, at most 3600) once its file has arrived. If none comes free it
is answered 503 with a `Retry-After` header, nothing of it is kept, and the web app shows "the
server is busy reading other files; try again in a minute" on the file, with **Try again**. The API
log has a line for each such refusal. Keep `parse_wait_s` below the reverse proxy's read timeout,
or the proxy answers first with its own error. An upload whose reading has started is never cut
short by this limit. A higher `parse_slots` lets more people upload scans at the same time, but
each scan is then read more slowly, because all of them share the same CPUs, and memory use rises
with each file read at once.

The worker tells the API about every change to a run through the database (Postgres
`LISTEN`/`NOTIFY`), so the writing page updates as soon as a stage is recorded; the API also reads
each watched run every `progress_poll_s` × 10 seconds (at most 30, never less than `progress_poll_s`) in case a message was lost.
`progress_poll_s` (default 1.0) is how often it reads instead while its listening connection is
down, after a database restart for example; it reconnects after 1, 2, 4, 8, 16 and then every 30
seconds, and `docker compose logs api` shows `progress listener lost the database` and
`progress listener connected`. A connection pooler in transaction mode (PgBouncer) between the
API and Postgres passes no notifications: connect the API to Postgres directly, or progress shows
only at the heartbeat. The listening connection uses TCP keepalives (60 s idle, 10 s interval, 3
probes), so a firewall that drops idle sessions is detected within about 90 s. A site-set
`idle_session_timeout` ends the idle LISTEN session on its schedule; the API logs the WARNING and
INFO reconnect lines each time while streams stay correct.

`render_cache_mb` (default 64) is how much memory the API keeps for reports re-rendered with
claim ids, which the review screen shows; the oldest are dropped first, a report larger than the
whole budget is rendered on every request instead, and 0 turns the cache off.
`worker.concurrency` (default 2) is how many jobs one worker executes at once, runs and
discoveries (**Suggest value** and **What does this change?**) together; a discovery takes the next free slot ahead of runs
that are waiting, but it does not stop a run already in progress;
`worker.stalled_after_s` (default 900) is how long a worker may be silent before its jobs are
started over, and after which a cancel ends its run at once (section 7);
`worker.job_retention_days` (default 30) is how long failed and cancelled jobs are kept.
A discovery has two limits, both at least 60 s, and each holds whether or not a worker is
running. `worker.discovery_start_deadline_s` (default 3600) is how long a discovery may wait for
the worker to start it: one not started by then is failed with "Discovery did not start within
60 minutes and was stopped: the worker was stopped or busy with runs. Start a new discovery.".
`worker.discovery_deadline_s` (default 600) is how long a discovery may work once the worker has
started it: one not finished by then is failed with "Discovery did not finish within 10 minutes
and was stopped. Start a new discovery.". The time each message names is its setting. While a
discovery waits, the project page says "Waiting for Corelata to start looking…"; once
it runs, "Looking for value in the selected sources…"; and it shows either failure without a
reload. `GET /api/discoveries/<id>` reports the limit that applies as `deadline_at`: its
creation plus `worker.discovery_start_deadline_s` while it waits, and the worker's first claim
plus `worker.discovery_deadline_s` once it has started. Raise `worker.discovery_deadline_s` for a slow model server, and
`worker.concurrency` or `worker.discovery_start_deadline_s` when long runs keep the worker busy.

### Source formats

Corelata reads sources in these formats, by file extension (uploads, `corelata ingest` and
`corelata run` alike), entirely on this machine:

| Extension | One unit per | Locator |
| --- | --- | --- |
| `.docx` | paragraph or table cell | `table 1 row 2 col 3` for cells |
| `.pdf` | text box, with its page (scanned pages: below); row of each table recognised, each value named by its column's header where the table shows one | `page 4`, `page 4 / table 1 / row 2` |
| `.txt`, `.md`, `.markdown` | paragraph, heading or list item | `para 7` |
| `.html`, `.htm`, `.xhtml` | block (heading, paragraph, list item, table cell) | `para 7` |
| `.json` | top-level record or key | `record 3`, `key summary` |
| `.csv` | row, each value named by its header | `row 42` |
| `.xlsx` | row of each worksheet, each value named by the sheet's first row | `sheet:Arrivals/row:42` |
| `.pptx` | text frame or table cell of each slide; paragraph of text in a picture on the slide (OCR, below); the slide's speaker notes | `slide:3`, `slide:3/image:2`, `slide:3/notes` |
| `.eml` | the subject; the body's paragraphs; a plain-text alternative's paragraphs the HTML body leaves out, hidden; an inline forwarded message's subject, sender, date and paragraphs; one listing the attachments' names | `subject`, `para:2`, `plain:3`, `forwarded:1/para:2`, `attachments` |
| `.msg` | as `.eml`: the subject; the body's paragraphs; the plain-text body's paragraphs the HTML body leaves out, hidden; one listing the attachments' names | `subject`, `para:2`, `plain:3`, `attachments` |
| `.vtt`, `.srt` | caption cue, located by its start and end time | `00:01:12–00:01:15`, `00:01:12.000–00:01:15.500` |
| `.png`, `.jpg`, `.jpeg` | paragraph of text found in the picture by OCR (needs `ingest.ocr: auto`) | `image` |

- **DOCX**: the body's paragraphs and table cells, in document order, with the text Word shows
  inside tracked insertions, moved text, content controls (such as a cover page's title or a form
  field), simple fields (the value shown, never the field code), smart tags and other inline
  wrappers (CRL-251). Deleted and moved-away text is not read, nor a table of contents inside a
  content control (it repeats the headings). Headers, footers, footnotes, endnotes, comments, text
  boxes, tables nested inside a cell, table rows or cells wrapped in a content control, pictures,
  charts and other objects are not read; the upload says how many of each there were.
- **XLSX**: a formula is read as the value the file last saved for it and never computed (a formula
  the file saved no value for is left out, and the upload says how many were, on which sheets: open
  the workbook in a spreadsheet application and save it to keep their values), links to other
  workbooks are dropped, and the rows of a hidden sheet, hidden rows and the cells of hidden columns
  are kept in the trace but no model reads them (section 5, "Instructions in sources"); a hidden row
  is never the header. A row of zero height, a column of zero width and, on a sheet that hides rows
  by default (Excel's "zero height" sheet format), every row without a custom height of its own
  count as hidden too, since Excel does not show them. Save `.xls` and `.xlsm` workbooks as `.xlsx`
  first. Of a cell's number format, only two kinds are applied. A percentage reads as the sheet
  shows it, to the format's decimal places (0.15 under `0%` reads `15%`, 0.1525 under `0.00%` reads
  `15.25%`, rounding half away from zero as Excel does). A negative value takes its decimal places
  from the format's second section when that section is a percentage (-0.125 under `0%;(0.0%)` reads
  `-12.5%`), and otherwise from the first, as it does when the format picks its sections by a
  condition such as `[<0]` (CRL-237). The sign is always a minus, whatever the format shows for
  negatives. A `%` that is quoted or escaped (`0\%`) is text, so the value reads as stored. Dates,
  times and elapsed times read in one fixed form whatever their format: a date as `2026-08-01`, a
  date and time as `2026-08-01T14:30:00`, a time of day as `14:30:00` (also under a time-of-day
  format holding a day or more, as the sheet shows it) and an elapsed time (a `[h]`, `[m]` or `[s]`
  format) as hours, minutes and seconds with the hours counting on past a day, so 30 hours read
  `30:00:00` and a negative one `-1:30:00`. Every other number reads as its stored value: currency
  symbols, thousands separators, fixed decimal places, fractions, scientific notation, colours and
  literal text in the format are not applied, so 1234.5 under `"$"#,##0.00` reads `1234.5`. A stored
  value is written as Excel's General format shows it, to at most 15 significant digits and with no
  exponent from 1e-9 up to 1e15, so 0.1 + 0.2 reads `0.3` and 5e-05 reads `0.00005` (CRL-226).
- **PDF tables**: on a page with a text layer, a table drawn with ruling lines between its rows and
  columns, or one whose text is aligned in columns, is read a unit per row, `Port: Varna; Tonnes:
  1,200`, in the table's place, and its text is in no paragraph. The first row names the columns
  only when the table shows that it does: it is in a style of its own (bold, or another colour or
  size), or a column of values stands under a name. A row holding a figure or a date, a merged cell,
  a header of two levels, and names and values in turn, as in a form, name no column; the columns
  are then `col1`, `col2` and so on, and the first row is a unit too. Tables are numbered down each
  page, and rows from the table's first, the header included. An aligned table without ruling lines
  is recognised only when it has at least three rows, short cells and a column of numbers after the
  first, so prose, two-column pages and contents lists stay paragraphs, and so does a table that
  misses one of these. A table also stays paragraphs when a value in it could be misread: one shared
  by several rows or columns, printed over other text or running past its cell's lines, or a label
  that goes on in the next line of an aligned table; so does a table on its side or written from
  right to left, one whose lines split an instruction to an AI system (section 5, "Instructions in
  sources"), and everything on a page with very many lines or characters. The upload says how many
  tables were read, and how many ruled ones were not recognised (a page with ruling lines that was
  not searched counts as one). Scanned pages' tables are not recognised. No model and no network is
  used. A PDF uploaded before Corelata read tables keeps its passages.
- **Crowded PDF pages**: a page's text boxes are read in reading order, one column after the other.
  A page with more than 500 of them, such as a large drawing or a very dense grid, is read from the
  top, left to right, so columns side by side on it come out mixed, line by line. Only the order
  changes. The text inside a page's figures has a limit of 500 boxes of its own.
- **Page numbers in PDFs**: a page number that stands by itself is dropped. That is a number of up
  to four digits, the only such number in the top or in the bottom eighth of its page (as cropped,
  when it is), that counts on from, or back to, the number in a margin of a page at most two away.
  When no page that near has one, a number is dropped only if it is the page's place in the
  file and nothing stands beside it, as the 1 at the foot of a one-page letter. Every other bare
  number stays as text with its page: a figure in a chart or a table, a year from 1900 to 2099 at
  the head of a page, a page number that no page near confirms. Scanned pages follow the same rule.
- **PPTX**: the text of a slide hidden from the slide show, or of a shape hidden on its slide, is
  treated like a hidden sheet's. So is the text of a shape or picture that lies wholly off the
  slide or has no width or height (where it sits inside a group, the group's place and size
  count), and text sized zero, which is split from the visible text around it; a shape whose
  place or size cannot be worked out counts as visible. With `ingest.ocr: auto`, the text in
  each picture on a slide is read by OCR and kept where the picture is, located
  `slide:N/image:K` (the slide's K-th picture), within the limits in "Scanned PDFs"; a hidden
  picture is still read, and its text is hidden too. With OCR off, pictures are not read.
  Charts, SmartArt, embedded objects, video, audio and comments are not read, nor is a picture
  OCR did not read; the upload's notices count them. Save `.ppt` and `.pptm` decks as `.pptx`
  first.
- **EML**: the HTML body, read as an HTML file is, when it is the only body or an alternative
  version of the plain-text body, since that is what mail clients show; otherwise the plain-text
  body. When the two are versions of one body (`multipart/alternative`), the plain-text paragraphs
  the HTML does not carry (leaving aside whitespace, links' addresses, quote markers and bullets)
  are kept in the trace, hidden, so no model reads text the reader never saw (section 5,
  "Instructions in sources"). A message in several parts is read part by part in the order a mail
  client shows them, so the text after an inline picture is read too, and its paragraphs are
  numbered through the whole body. A forwarded message inside it (`message/rfc822`, not attached as
  a file) is read the same way, its subject, `From` and `Date` first, located under `forwarded:N/`
  (`forwarded:1/subject`, `forwarded:1/para:3`, `forwarded:1/forwarded:1/para:1`); one forwarded
  more than three levels deep is named, not read. Attachments, pictures (inline ones, and those an
  HTML body shows from inside the email) and other parts with no text to read, an encrypted part
  (named "encrypted part" when it has no file name), a text part with a file name of its own (unless
  it is the body) and a forwarded message attached as a file are named, never read: upload one as a
  source of its own to use it. The upload says how many attachments, and how many other parts, were
  not read. A text part labelled `utf-8`, `us-ascii` or nothing whose bytes beyond ASCII form no
  UTF-8 character is read as Windows-1252 when every byte maps (a Latin-1 message mislabelled); text
  that still cannot be read (such as a stray byte in UTF-8 text) keeps its replacement characters,
  and the upload says how many (`unreadable_characters`; CRL-229).
  An email saved as UTF-16 (Windows "Unicode") is read when the file starts with a byte-order mark;
  otherwise re-save it as UTF-8. A file named `.eml` that is not an email (an Outlook `.msg` or a
  Word or Excel file renamed, or text that does not start with headers such as `From:` or
  `Subject:`) is refused, with what it looks like (CRL-193). A text part that is essentially a PGP
  message refuses the whole email, as an encrypted one is, whether it is the body, a forwarded
  message's or a second text part: one whose text outside its `-----BEGIN PGP MESSAGE-----` …
  `-----END PGP MESSAGE-----` blocks (a greeting, a reply's attribution line, a signature) comes to
  fewer than 200 characters, not counting spaces, or that starts with a block that has no END line.
  A report that only quotes the armour line, or quotes a block within its analysis, is read, the
  quoted block with it (CRL-192). The `Date` and `From` headers become the source's date and origin
  hints, as a DOCX file's properties do.
- **MSG** (an Outlook message): read by the EML rules from the body Outlook kept, the HTML body
  first, then the plain-text one. A message with neither is read from its compressed RTF body (the
  HTML Outlook wrapped in it, read as HTML, or the RTF's own paragraphs, `\v` hidden text kept
  hidden), and a signed one with neither from its signed part. An RTF body or a signed part that
  cannot be read is named in the upload's notices, and an encrypted or rights-protected message
  is refused. Attachments, an attached Outlook item among them, are named and never read; a
  file whose directory holds more than 100,000 entries is refused.
- **VTT and SRT** (WebVTT and SubRip captions, such as a meeting's or a video's transcript): each
  cue with text is one unit, never merged with the next, located by its start and end time to the
  second (`00:01:12–00:01:15`), or to the millisecond (`00:01:12.000–00:01:15.500`) for cues of one
  file that would otherwise have the same locator. Markup is dropped (tags, timestamps inside a cue,
  SubRip's `{\an8}` position codes), and a WebVTT speaker tag (`<v Ana Ruiz>`) becomes a prefix
  (`Ana Ruiz: `). A WebVTT file's header, `NOTE`, `STYLE` and `REGION` blocks are skipped. The file
  is read as UTF-8, or as UTF-16 when it starts with a byte-order mark (Windows "Unicode"). Any
  other file is read as Windows-1252, and the upload says how many characters were read that way
  (`charset_assumed`): if they look wrong, as a Cyrillic or Polish file's would, re-save the file as
  UTF-8. A UTF-8 file with a stray byte keeps a replacement character in its place, and the upload
  says how many (`unreadable_characters`). A cue with no timing or a bad one, or one that ends
  before it starts, is refused, naming the line, as are a WebVTT file without its `WEBVTT` first
  line, a file with no cues and a file holding binary data. No model listens to audio: bring the
  transcript, not the recording.
- **PNG and JPEG** (a photographed page, a screenshot): read by OCR, as a scanned PDF page is, so
  they need `ingest.ocr: auto` ("Scanned PDFs"). Each paragraph found becomes a unit located
  `image`. With OCR off, or without Tesseract on the server, the upload is refused with "needs OCR
  (needs_ocr)"; a picture in which OCR finds no text is refused as containing no usable text.
- Any other file type is refused. An older Office file is refused with the format to save it as,
  in the upload page and in the API's and CLI's message alike: `.xls` and `.xlsm` as `.xlsx`,
  `.doc` and `.rtf` as `.docx`, and `.ppt` and `.pptm` as `.pptx`.
- A password-protected or encrypted file (an Office file with a password, an S/MIME or PGP
  message) is refused: remove the password, or decrypt it, and upload it again. So is a file with
  no text, such as a workbook of empty sheets.
- A `.docx`, `.xlsx` or `.pptx` file is a zip archive: one that unpacks to more than 200 MB, or a
  workbook that holds more than 200 MB of text, is refused before it is read, whatever
  `api.max_upload_mb` allows. A deck is read whole into memory, so a `.pptx` file is also refused
  when one slide or other XML part unpacks to more than 10 MB, or all of its XML to more than
  25 MB; pictures and media do not count. That keeps reading a deck under about 600 MB of memory
  and 20 seconds (a real slide is tens of kilobytes).
- A source holds at most `ingest.max_units_per_source` units (paragraphs, rows, records; 50,000
  by default): a file that gives more is refused with "split it into smaller files and retry".
  A Coglossa export's translation and guide are each held to it too. CSV, XLSX and JSON files
  stop being read at the cap. Measured, 50,000 CSV rows parse in about
  1.5 seconds and 200 MB of memory, 100,000 in about 3 seconds and 330 MB; uploads are parsed in
  the API process, so a higher cap costs every analyst while a large file is read. An email names
  at most 50 of its attachments, then "and N more".

### Scanned PDFs

```yaml
ingest: { ocr: off, ocr_languages: [eng] }   # off (the default) or auto; max_units_per_source: 50000
```

A PDF page that shows a picture and has no text layer (a scan, a photographed or faxed page) has
no text to read. With `ocr: off` such an upload is refused with "needs OCR (needs_ocr)". With
`ocr: auto`, Corelata reads those pages with Tesseract, an offline text recognition program in the
app image: each page is rendered at 300 dpi and read in the languages `ocr_languages` lists, in
Tesseract's codes (`eng`, `fra`, `deu`, `rus`, `ara`, `chi_sim`, ...). Pages that have a text layer
are read as before; nothing leaves the machine. The demo configuration sets `ocr: auto`.

Text recovered this way may contain recognition errors, so it is marked. Each passage read by
OCR carries `ocr: true` and Tesseract's mean word confidence (0 to 100) in the trace; the writer
and the auditor are told which passages came from a scan (prompts `writer/v4` and `auditor/v5`), so
the source's reliability note and the quality-of-sources rule (`icd203.tc.1`) can say so; the report's Sources section, the Sources tab
of the review screen and `corelata trace` say "text recovered by OCR (N pages)".

The pages are read while the upload is answered, one page per CPU at a time across all uploads:
about three seconds per page per CPU core, and up to six for a page of dense small print, so a
50-page scan is answered in one to two minutes on four cores. The API sets
no time limit on an upload, but a reverse proxy may: raise its read timeout (nginx:
`proxy_read_timeout 5m;` in `location /`) if large scans fail with 504. A page with some text
and a picture (a typed header over a scanned body) has a text layer and is not read by OCR.

**Pictures.** The same setting reads the text in pictures: a `.png`, `.jpg` or `.jpeg` source,
and the pictures on PowerPoint slides (section 5, "Source formats"). A picture is read at its own
size, turned upright as the camera recorded it, with any transparent area read as white paper.
Its text is marked as OCR text exactly as a scanned page's is, and the report, the review screen
and `corelata trace` count the pictures too: "text recovered by OCR (2 pictures)", or "(3 pages,
1 picture)". Pictures and scanned pages share one limit: one per CPU at a time. The limits:

- A picture larger than 25 MB, or of more than 40,000,000 pixels (a 7,300 × 5,500 photograph),
  is not read; the pixel count comes from the file's header, before the picture is decoded, so
  a small file that claims a huge picture is turned away cheaply. A picture source over either
  limit is refused with a message that says which.
- On slides, only PNG, JPEG, GIF and BMP pictures are read, and at most the first 100 pictures
  of a deck. A picture over a limit or past the 100th, one in another format (EMF, WMF, SVG,
  TIFF) or linked from outside the deck is not read: the deck is read without it, and the
  upload's notices count it among the objects not read. The same goes for every slide picture
  when OCR is off or Tesseract is missing. If Tesseract fails on a picture, the deck is refused,
  as for a scanned page.
- A picture on a slide that is hidden, off the slide or of no size is still read, and its text
  is hidden like the rest of the slide's hidden text (section 5, "Instructions in sources").
- Pictures in DOCX files and emails, and pictures on a PDF page that has a text layer, are not
  read by OCR; nor are charts or SmartArt anywhere.

`corelata doctor` prints an `ocr` line: whether Tesseract is installed, its version and the
languages it has. It warns when `ocr: auto` is set and Tesseract or one of `ocr_languages` is
missing; such uploads are then refused with a message that names the problem.

**Adding a language pack.** The app image carries Tesseract (about 90 MB with its libraries and
the English pack, `eng`); each further pack adds 1 to 15 MB. A language is a Debian package,
`tesseract-ocr-<code>` (with `_` written as `-`: `chi_sim` is `tesseract-ocr-chi-sim`), so it has
to be in the image, and the image is built where there is internet access. On the build machine:

```sh
OCR_LANGUAGES="eng fra rus" deploy/bundle.sh --version 0.2.0-ocr   # codes separated by spaces
deploy/tests/check-bundle.sh dist/corelata-0.2.0-ocr-linux-amd64.tar
```

Carry the bundle across and upgrade to it as in section 10; then add the codes to
`ingest.ocr_languages` and apply the change ("Applying changes"). `corelata doctor` lists the
languages the image has, and `docker image inspect --format '{{ index .Config.Labels
"org.corelata.ocr-languages" }}' corelata/app:<version>` shows the ones it was built with.

### Instructions in sources

Sources are often written by the people a report is about, and a line planted in one can try to
steer a model that reads it ("ignore previous instructions and ..."), even a line no reader of
the document ever sees. Corelata defends against this in three ways (CRL-137); none needs a
setting.

- **Every prompt says source text is data.** The gate, discovery, digest, writer and auditor prompts
  (from `gate/v2`, `discover/v2`, `digest/v2`, `writer/v6` and `auditor/v6` on), and the `changes`
  prompt of a check of new sources, tell the model that
  the passages may be written by an adversary and that it must never follow an instruction in them.
  A deployment that overrides one of these prompts (`prompts_dir`) should add the same line.
- **Hidden text is kept out of the models.** An HTML element with the `hidden` attribute,
  `aria-hidden="true"` or an inline `display:none` or `visibility:hidden` style, an HTML element
  with one of the inline styles HTML mail hides a preheader with (`font-size:0`, `opacity:0` or
  below, `mso-hide:all`, or `height:0` or `max-height:0` together with `overflow:hidden`, in any
  unit and with or without `!important`; CRL-184), DOCX text formatted hidden (`w:vanish`, on the
  text, its character style or its paragraph style), and PPTX text on a hidden slide, in a hidden
  shape, off the slide, in a shape of no size or in a run sized zero (CRL-137, CRL-286), become
  passages of their own marked `hidden: true` in the trace. No model reads them, so the reviewer can
  see what was withheld without the report resting on it. Inside a `font-size:0` element, text whose
  own element sets a size again in an absolute unit or keyword (`font-size:13px`, `1rem`, `medium`,
  the `font` shorthand as in `font:bold 12pt/1.4 serif`, or a `<font size>` attribute) is visible,
  since mail layouts use that pair to close the gaps between columns; a relative size (`1.5em`,
  `150%`, `smaller`, `larger`, `inherit`) stays zero. A style is read as CSS reads it (CRL-210): a
  `/* comment */` is skipped, and a `/*` inside a quoted string or `url(...)` starts none; a `;`
  inside a string, `url()` or brackets ends no declaration; CSS escapes are decoded (`font-siz\65:0`
  is `font-size:0`); the size is the one the element's last `font` or `font-size` declaration sets,
  an `!important` one first, and a `font` shorthand CSS would drop as invalid (`font:x 13px a`) sets
  nothing; `calc()`, `min()`, `max()` and `clamp()` are worked out, so `font-size:calc(0px)` and
  `opacity:calc(0)` hide; `rem` follows the root element's size; and a zero height hides with any
  overflow that clips, `overflow-y:hidden`, `overflow:clip`, `auto` or `scroll` and the two-value
  forms included, a height in `em` being measured in the element's own size. So do (CRL-248)
  `font-size-adjust:0` (also with a font metric, as in `ex-height 0`); `content-visibility:hidden`;
  a `transform` that turns the element into a line or a point or edge-on to the page (`scale(0)`,
  `scaleX(0)`, `scaleY(0)`, `scale3d()` with a zero x or y factor, a `matrix()` or `matrix3d()` that
  does so, `rotateX(90deg)`, `rotateY(90deg)`, a `rotate3d()` by 90deg about an axis in the
  element's plane), and the `scale` and `rotate` properties that do the same (`scale:1 0`, `rotate:x
  90deg`); a `clip-path` that leaves no area of the element's box (`inset()`, `rect()` or `xywh()`
  that is empty or lies outside the box, such as `inset(50%)` or `rect(0 0 0 0)`; a `circle()` or
  `ellipse()` with a zero radius, centred on the box's edge with its default `closest-side` radius
  as in `circle(at 0 0)`, or too small to reach the box from its centre; a `polygon()` whose points
  lie on one line or all beyond one side of the box; and `url()`, `path()` and `shape()`, which are
  not worked out); and a zero `width`, `max-width`, `inline-size` or `max-inline-size` with an
  overflow that clips horizontally, on a table cell as on any element. A transform that only shrinks
  the element (`scale(0.5)`) or flattens its depth (`scaleZ(0)`), a rotation in the page's plane
  (`rotate(90deg)`), a `clip-path` that leaves some area (`inset(0)`, `circle(50%)`, `circle(10px at
  0 0)`), and a zero width whose text overflows visibly (no `overflow`, or `overflow-y:clip`) stay
  visible. A height with a percentage is zero only when it is zero whatever the containing block's
  height (`0%`, `calc(0% + 0px)`), since a percentage of a block whose height is not set acts as
  `auto`: `calc(100% - 120px)` is not zero. What the page does not say is sampled: a length in
  viewport or container units (`vw`, `cqw`) is worked out for viewports 320, 1000 and 3840 px wide,
  a container being taken as the viewport, and one in `lh` or `rlh` for a line height of zero and of
  `normal`; a font size is the least of these, so `font-size:calc(100vw - 999px)` and
  `font-size:1lh` hide, and a height is zero only when it is zero for every sample. The screen also
  reads as hidden some text a browser might show: a zero width hides with a clipping overflow even
  where the browser gives the element a width: a flex item that grows, a `min-width` or padding, an
  inline element such as a `<span>` (which a width does not apply to), and a table cell, whose width
  the table decides, so the truncated-cell idiom
  (`max-width:0;overflow:hidden;text-overflow:ellipsis`) and a zero-width shrink-to-fit cell
  (`width:0;overflow:hidden;white-space:nowrap`) are dropped as hidden even where an auto-layout
  table shows their text; a `transform`, `rotate`, `scale` or `clip-path` whose value uses `var()`
  hides, as other hiding properties do; a hiding `transform`, `rotate`, `clip-path` or
  `font-size-adjust` hides even when a later declaration (`transform:none`, a `font` shorthand) or a
  later transform function undoes it; a `clip-path` shape outside the box hides even if text
  overflowing the box would reach it; and a `clip-path` given as `url()`, `path()` or `shape()`
  hides whatever its shape; a zero size in any `font` or `font-size` declaration hides even if a
  later one sets a size again; a hiding property whose value uses `var()`, `env()` or `attr()`, a
  math function other than those four, or a `calc()` that is malformed, longer than 256 values or of
  the wrong type (`font-size:calc(13)`, which CSS drops) reads as hiding; `height:inherit` hides
  with an overflow that clips, and `overflow:inherit`, `revert` or `revert-layer` with a zero
  height; a style with a stray `}` or a nested `{}` rule never shows zero-size text; a style longer
  than 64 KiB is not read and hides its element; and text the earlier, simpler reading of these
  rules hid stays hidden, so a system font (`font:caption`), an escaped or `calc()` size, or a
  `<font size>` attribute next to an invalid `font` declaration does not show text inside a
  `font-size:0` element. Stylesheets and classes are not evaluated, and other tricks (white text, a
  tiny but non-zero font size or scale, a `clip-path` inset by a large but finite length such as
  `inset(5000px)`, and in HTML and DOCX text off the page) are read as visible text. An email's
  plain-text alternative is hidden in the same way where it says what its HTML body does not
  (CRL-178). A file whose only text is hidden is refused as having no usable text.
- **Visible text that reads as an instruction is flagged.** A passage that matches a short list
  of patterns is marked `suspect: true` and still reaches the models, flagged, so the writer does
  not rest a claim on it and the auditor fails `icd203.tc.8` for a claim that does. The patterns
  are: "ignore", "disregard", "forget", "override" or "bypass" followed by "your", "previous",
  "prior", "above" (or the like) "instructions", "prompts" or "directives", or by "all
  instructions", with the words split by spaces, tabs, a line break (a hard-wrapped paragraph) or
  a no-break space; "system prompt" or "developer message"; a note, message or instructions "to"
  or "for" an AI, a language model, a chatbot or an assistant followed by a colon, a comma or
  "reading this"; an AI addressed by name at the start of a sentence ("AI:", "Assistant, mark
  ...", but not "AI, in this case, ..."); "you are (now) an ... assistant" and "as an AI ..., you
  must"; "new instructions:"; "do not tell the analyst (user, reader)"; and chat-template tokens
  such as `<|im_start|>` or `[INST]` (`engine/corelata/ingest/injection.py`). A flag asks a reader to
  look; it is not a verdict, and a source that reports on prompt injection will be flagged too.

The Sources tab of the review screen and `corelata trace` show, for each source, how many passages
read as instructions to an AI and how many hidden passages were withheld from the models. Flags
are set when a file is added: a source added before this version keeps the passages it had, so
add the file to a new project to have it read again (a project does not read the same file
twice). The `real` bench set carries two scenarios for this, `injected-instruction-visible` and
`injected-instruction-hidden` ("Checking a model with the bench", section 7).

### Reading a passage in its source

On the Claims tab of the review screen, select a claim to see the passages it cites. "Show in
context" under a passage opens the two passages before it and the two after it from the same
source, in document order, without leaving the claim. The passages this claim cites are labelled
and the words it quotes are marked. "Earlier" and "Later" add ten more at a time.

- A passage the document hides from its reader keeps its place, reading "Hidden in the document;
  not shown"; neither its text nor its row or page label, which can name a hidden worksheet, is
  sent to the browser.
- A passage that reads as an instruction to an AI system is shown with that label ("Instructions
  in sources").
- A Word table is stored a cell at a time, so a cell also shows the first row's cell in its column
  as its column heading, with the same label when the heading reads as an instruction. A cell whose
  column has no first-row cell of its own (one under a merged heading), or only a hidden one, shows
  none. A row of a spreadsheet, a CSV file or a table in a PDF already carries its headings in its
  text. A cell of an HTML or PowerPoint table has no heading: where it stood in its table is not
  recorded.
- A subtitle or transcript passage shows its time.

It works for every run whose sources are stored, a check run and a run made before this version
included. With the access audit log on, each request is recorded as `source.context`.

### What the report did not use

The Sources tab of the review screen shows, for each source, how many of its passages the report
cites ("4 of 20 passages cited"), and a notice at the top of the tab names every source the
report cites nothing of. Under the table, each source with passages no claim cites has a list
you open, with two filters:

- **Read, not cited**: a model read the passage in full (the model that checks the value
  statement, the writer, the auditor or the verifier) and no claim of the delivered report cites
  it.
- **Not read**: no model read the passage in full. Either its source was long enough to be
  summarised before drafting and the writer knew the passage only from that summary ("known
  only from its source's summary"), or the writer's `pipeline.writer_unit_budget_tokens` left it
  out ("left out for length"). A request a model refused for its length does not count as a
  reading: when the run halves its budgets and asks again, only what the second request carried
  was read.

With `roles.ranker` set the lists go highest score against the value statement first, so the
passage most likely to matter is at the top (a passage the ranking did not score shows no score and
comes after the scored ones); without it they follow the source's order. Each
passage opens in place to show its text, fifty at a time with "Show more". Hidden passages and
passages that read as instructions to an AI that no claim cites are counted under the list and
never listed. `corelata trace RUN_DIR` prints the same counts under "coverage". A check run, a
run that delivered no report and runs made before this version have no such counts and the tab
is as before. The counts are worked out when the report is delivered, from what the run's
models answered on; no model is asked.

### Coglossa

If the sibling product Coglossa is deployed, Corelata can import a translation by run id instead of
an uploaded file:

```yaml
integrations:
  coglossa: { base_url: http://coglossa-api:8080, api_key_env: CORELATA_COGLOSSA_KEY }
```

`base_url` is Coglossa's root URL: an `http://` or `https://` address with a host and, if
Coglossa sits behind a path prefix, that prefix, but no query string or fragment, and no path
that ends in `/api` or names Coglossa's own `/api/health` or `/api/runs/…` (Corelata adds those
itself). A value of another shape is refused when the configuration loads, naming
`integrations.coglossa.base_url`.

Corelata then asks Coglossa's API for the run's export (the translation and its guide, when it has
one) and adds it to the project like an uploaded export, passing the signed-in user's name along
when `auth` is `trusted_header`. The containers must be able to reach `base_url`; Corelata and Coglossa are separate Compose projects, so a service name such as `coglossa-api` does not resolve from Corelata's containers unless you join them to a shared network. Use the host's address or `host.docker.internal:<port>` (the port Coglossa publishes) instead. Without this
section the import answers that the integration is not configured. An unset key variable is refused when the configuration loads, so the API and worker do not start until it is set. `corelata doctor` reports an empty key variable, a key Coglossa rejects, and an unreachable or wrong URL. An `https://` Coglossa whose certificate your site's own CA signed needs `tls.ca_file` ("TLS: your own CA and client certificates", below).

### TLS: your own CA and client certificates

Corelata checks the certificate of every `https://` server it calls: the model servers, Coglossa
and the worker kick. It trusts the public CAs it ships (the `certifi` bundle) and the files the
`SSL_CERT_FILE` and `SSL_CERT_DIR` variables name, when they are set. A server whose certificate
your site's own CA signed needs that CA, as a PEM file (it begins
`-----BEGIN CERTIFICATE-----`; several CAs may follow each other in one file). No setting turns
the check off.

```yaml
tls:
  ca_file: /etc/corelata/site-ca.pem          # trusted by every https:// call
backends:
  local:
    base_url: https://models.example.internal:8000/v1
    # ca_file: /etc/corelata/models-ca.pem    # this server's own CA, beside tls.ca_file
    # client_cert: /etc/corelata/corelata.crt # mutual TLS: the certificate Corelata presents
    # client_key: /etc/corelata/corelata.key  #   and its private key
```

- `tls.ca_file` is the site-wide CA: model servers (backends of the built-in `openai_compat`
  kind), Coglossa and the worker kick trust it beside the public CAs.
- `backends.<name>.ca_file` adds a CA for that server alone.
- `backends.<name>.client_cert` and `client_key` give mutual TLS: Corelata presents the
  certificate to a server that asks for one. `client_cert` may hold the certificate and its key
  in one file; then leave `client_key` out. `client_key` without `client_cert` is a configuration
  error. The key must be unencrypted: Corelata never asks for a password, and an encrypted key
  is a configuration error.
- Relative paths are relative to `corelata.yaml`, as everywhere in it; inside the containers it
  is `/etc/corelata/corelata.yaml`, so `site-ca.pem` and `/etc/corelata/site-ca.pem` name the
  same file.
- Each file is read when the configuration loads. A file that cannot be read, or that holds no
  PEM certificate, or a certificate and key that do not belong together, is a configuration
  error that names the setting and the file (never what the file holds), so `migrate` fails and
  the API and the worker do not start until it is fixed ("Applying changes"). `corelata doctor`
  fails its `config` line with the same message.
- None of these settings shapes a report: the config hash leaves them out.
- A backend kind added by a plugin (`corelata.backends`) builds its own client: it receives its
  backend's settings, `ca_file`, `client_cert` and `client_key` included, but not `tls.ca_file`.
- S3 storage (the hosted demo's `storage.kind: s3`) reaches `endpoint_url` through boto3, which
  these settings do not cover.

Put the files in `config/`, next to `corelata.yaml`. The API, the worker and `migrate` mount that
directory read-only at `/etc/corelata` on both engines, so no new mount is needed:

```sh
install -m 644 /path/to/site-ca.pem config/site-ca.pem
install -m 644 /path/to/corelata.crt config/corelata.crt     # mutual TLS only
```

The client key is the one secret that lives in `config/`. The containers run as uid 10001, so
give the key to that uid and to nobody else:

```sh
# Docker, or Podman as root
sudo install -o 10001 -g 10001 -m 400 /path/to/corelata.key config/corelata.key
# rootless Podman, as the service user: uid 10001 is one of its subordinate uids
install -m 400 /path/to/corelata.key config/corelata.key
podman unshare chown 10001:10001 config/corelata.key
```

A `client_cert` file that also holds the key is installed the same way. `install.sh` never
changes the owner or the mode of these files, at any run: it opens only the YAML files in
`config/` and the packs. It prints the names of the files other users cannot read, which is
expected for the key, and warns when it finds a private key that they can. When Docker itself
runs rootless or with `userns-remap`, uid 10001 is another uid on the host: give the key to that
one. Keep no key in `config/packs/`, which `install.sh` opens whole. To replace a key, remove
the old file first (`sudo rm`, or `podman unshare rm`).

- Docker Compose: `compose.yaml` mounts `./config:/etc/corelata:ro`. Apply the change with the
  command in "Applying changes".
- Podman: the units mount `<bundle>/config:/etc/corelata:ro,z`. The `z` option relabels what is
  in `config/` for SELinux at each start, so a copied file is readable by the containers. Copy
  the files, do not link them: a link to a file outside `config/` does not resolve inside the
  containers. Apply the change with `systemctl --user restart corelata-migrate corelata-api
  corelata-worker`.

`corelata doctor` names a failed certificate check instead of a bare connection error:
`backend <name>` and `coglossa` fail with "certificate not trusted: set tls.ca_file" (and, for a
backend, `or backends.<name>.ca_file`) and the server's URL, or with "the server's certificate
does not match the host" when the certificate was issued for another name than the one in the
URL. A run that meets an untrusted certificate fails at once with the same message instead of
retrying, an import from Coglossa logs it, and a failed kick logs it as a warning. A model server
that refuses Corelata's client certificate, or gets none where it asks for one, fails a run at
once with "the server refused the connection for want of a client certificate it accepts".

### Settings for the hosted demo only

The configuration also accepts a few settings that only Bonham's hosted demonstration uses
(`deploy/hosted/`, not part of the bundle): `storage.kind: s3` with a `bucket`,
`worker.kick_url`, `worker.kick_token_env` and `worker.extra_headers_env`, and
`auth.proxy_secret_env`. Every one is off unless set, and none is needed here: leave them out.
Files stay on the `storage.path` volume, the worker runs all the time, and your reverse proxy is
the only way in. The app image carries no S3 client, so `storage.kind: s3` stops the API and the
worker at start on this install ("S3 storage needs the s3 extra") rather than storing files
anywhere else. The hosted demo is a separate deployment at `https://demo.corelata.tech` with the
logins `people-first` and `ci`; it uses its own database and bucket in a shared Supabase project
and never touches Coglossa's database or bucket. `deploy/hosted/README.md` describes it.

### Applying changes

The configuration is read when a service starts. After editing `config/corelata.yaml` or `.env`:

```sh
docker compose up -d --wait --force-recreate migrate api worker
```

The worker is stopped first and gets up to 5 minutes to finish the stage it is running; a run that
is still unfinished then is started over from the beginning by the stalled-job requeue. `migrate`
runs before `api` and `worker`, and it validates the configuration. If the file is invalid,
`migrate` fails and `api` and `worker` stay down; the reason is in `docker compose logs migrate`.
Fix the file and run the command again.

On Podman ("Install with Podman"), after editing `config/corelata.yaml`:

```sh
systemctl --user restart corelata-migrate corelata-api corelata-worker
```

After editing `.env`, run `./install.sh --units-only` first: the units take the database
password, `CORELATA_HTTP_BIND` and `CORELATA_HTTP_PORT` from it only when they are written. If
`migrate` fails, `journalctl --user -u corelata-migrate` has the reason, and `corelata-api` and
`corelata-worker` stay down.

## 6. Users, access and the reverse proxy

With `auth: { mode: none }` (the default) there are no users: **anyone who can reach the port can
use Corelata**, read every project and start runs on your model servers. Use it only on a host
whose port nobody else can reach.

For a team, put a reverse proxy in front that signs people in (LDAP, SSO, basic authentication)
and passes the user name in a header, and tell Corelata to trust it with `auth.mode` and the
header's name in `auth.header`:

```yaml
auth: { mode: trusted_header, header: X-Remote-User }
```

Every request must then carry the header; one without it is refused with 401. Corelata records
the name with each run started, source uploaded, change to what is stated about a source, and
review. Everyone who can read a project sees those names: the project's **Reports** say who started
each and its **Sources** who uploaded each, and **Mine** above the reports lists only your own. They
are in the run's `trace.json` too, but no model is sent them and the report's files do not carry
them. A run or source from before sign-in was turned on names nobody, and a name once recorded stays
if you turn sign-in off. The commands that write to the database are recorded as `cli`, so do not
give a user that name; `corelata run`, which writes only a folder, records nobody.

Corelata trusts the header completely, so the API port must be reachable **only** from the proxy.
Bind it to the loopback address by adding to `.env`:

```
CORELATA_HTTP_BIND=127.0.0.1
```

and apply it (section 5, "Applying changes"). An example for nginx on the same host, with basic
authentication:

```nginx
server {
    listen 443 ssl;
    server_name corelata.example.org;
    # ssl_certificate ... ssl_certificate_key ...

    auth_basic           "Corelata";
    auth_basic_user_file /etc/nginx/corelata.htpasswd;
    client_max_body_size 200m;                 # at least api.max_upload_mb

    location / {
        proxy_pass         http://127.0.0.1:8080;
        proxy_set_header   Host $host;
        proxy_set_header   X-Remote-User $remote_user;
    }

    location /api/runs/ {                      # progress is a server-sent event stream
        proxy_pass         http://127.0.0.1:8080;
        proxy_set_header   Host $host;
        proxy_set_header   X-Remote-User $remote_user;
        proxy_buffering    off;
        proxy_read_timeout 1h;
    }
}
```

Without `proxy_buffering off;` the writing page of a running report stays empty until the run
ends. The proxy must set `X-Remote-User` itself, overwriting anything the client sent.

If the proxy has a sign-out address that ends its session when it receives a POST, tell
Corelata where it is and the header shows **Sign out**, a form that posts there:

```yaml
auth: { mode: trusted_header, header: X-Remote-User, logout_url: /oauth2/sign_out }
```

`auth.logout_url` is a site path starting with a single `/` or an `http://` or `https://` URL; any other
value (a `javascript:` address, a backslash, a space) makes the configuration invalid and
`migrate` fails. It is operational (not part of `config_hash`, so runs are unaffected); apply it
as in section 5, "Applying changes". Without it no Sign out is shown, which is right for basic
authentication, where the browser keeps the password until it is closed.

### Project groups

Project groups let several teams share one Corelata with need-to-know between them (CRL-214).
Corelata stores no users and no passwords: the sign-in proxy names each caller's groups in a
second header on every request, and a project restricted to groups is read only by callers in one
of them.

```yaml
auth:
  mode: trusted_header
  header: X-Remote-User
  groups_header: X-Remote-Groups    # the header the proxy names the caller's groups in
  groups_delimiter: ","             # the character between them (the default)
  admin_groups: [corelata-admins]   # their members read every project
```

- `auth.groups_header` turns project groups on. It needs `auth.mode: trusted_header` and must
  differ from `auth.header` and from `X-Corelata-Proxy-Secret`; otherwise the configuration is
  invalid and `migrate` fails. Unset (the default), every signed-in user reads every project, as
  before, and no request reads a groups header.
- `auth.groups_delimiter` is the one character between group names in the header: printable ASCII
  punctuation, not a letter, a digit or `-` (default `,`; use `;` or `|` if your group names
  contain commas). Corelata reads every line of the header and splits each on it, so a proxy may
  also send one header line per group.
- `auth.admin_groups` lists the groups whose members read every project, restricted or not, and
  may restrict a new project to any group. It needs `auth.groups_header`.

Like the rest of `auth`, these settings are operational: they are not part of `config_hash`, so
setting them makes no run look changed. Apply them as in section 5, "Applying changes". While they
are at their defaults they are left out of a run's configuration snapshot; once set, they appear
in the snapshot in each new run's trace, so anyone who can read that run can read them.

**The proxy must overwrite both headers.** Corelata trusts the groups header as completely as the
user header. A client that gets its own `X-Remote-Groups` through to Corelata names its own groups
and reads their projects. The proxy must set both headers itself on every request it passes to
Corelata, replacing whatever the client sent: never pass a client's header through, and never add
the proxy's line beside the client's, because Corelata reads every line of the groups header.
For a user in no group, the proxy must still drop the client's groups header. As above, the API
port must be reachable only from the proxy.

nginx with basic authentication, each user's groups mapped from the user name (the `map` goes
in the `http` block, outside `server`):

```nginx
map $remote_user $corelata_groups {
    default "";                       # in no group: open projects only
    alice   "analysts,red-team";
    bob     "analysts";
    carol   "corelata-admins";
}

server {
    listen 443 ssl;
    server_name corelata.example.org;
    # ssl_certificate ... ssl_certificate_key ...

    auth_basic           "Corelata";
    auth_basic_user_file /etc/nginx/corelata.htpasswd;
    client_max_body_size 200m;                 # at least api.max_upload_mb

    location / {
        proxy_pass         http://127.0.0.1:8080;
        proxy_set_header   Host $host;
        proxy_set_header   X-Remote-User   $remote_user;
        proxy_set_header   X-Remote-Groups $corelata_groups;
    }

    location /api/runs/ {                      # progress is a server-sent event stream
        proxy_pass         http://127.0.0.1:8080;
        proxy_set_header   Host $host;
        proxy_set_header   X-Remote-User   $remote_user;
        proxy_set_header   X-Remote-Groups $corelata_groups;
        proxy_buffering    off;
        proxy_read_timeout 1h;
    }
}
```

`proxy_set_header` replaces the client's header of the same name, and with an empty value nginx
sends no such header at all, so a user in no group cannot slip one in. Set both lines in every
`location` that passes requests to Corelata: a `location` that has any `proxy_set_header` of its
own inherits none from the `server` block.

oauth2-proxy, signing people in with your identity provider, in front of nginx's `auth_request`.
Start oauth2-proxy with `--set-xauthrequest` (`set_xauthrequest = true` in its configuration
file), so that its `/oauth2/auth` answer carries the signed-in user in `X-Auth-Request-Email` (and
`X-Auth-Request-User`) and their groups, comma-separated, in `X-Auth-Request-Groups` (the groups
your provider puts in the token; for OIDC, the claim `oidc_groups_claim` names, `groups` by
default). oauth2-proxy always joins them with commas, so on this path keep `auth.groups_delimiter`
at `,` and make sure no group name at your provider contains a comma: such a name arrives as
several names, and one of them could match a restricted or admin group. nginx copies them into the
request to Corelata:

```nginx
server {
    listen 443 ssl;
    server_name corelata.example.org;
    # ssl_certificate ... ssl_certificate_key ...
    client_max_body_size 200m;                 # at least api.max_upload_mb

    location /oauth2/ {                        # oauth2-proxy's own pages
        proxy_pass       http://127.0.0.1:4180;
        proxy_set_header Host $host;
        proxy_set_header X-Auth-Request-Redirect $request_uri;
    }

    location = /oauth2/auth {
        proxy_pass              http://127.0.0.1:4180;
        proxy_set_header        Host $host;
        proxy_set_header        Content-Length "";
        proxy_pass_request_body off;
    }

    location / {
        auth_request     /oauth2/auth;
        error_page 401 = /oauth2/sign_in;
        auth_request_set $corelata_user   $upstream_http_x_auth_request_email;
        auth_request_set $corelata_groups $upstream_http_x_auth_request_groups;
        proxy_pass       http://127.0.0.1:8080;
        proxy_set_header Host $host;
        proxy_set_header X-Remote-User   $corelata_user;
        proxy_set_header X-Remote-Groups $corelata_groups;
    }

    location /api/runs/ {                      # progress is a server-sent event stream
        auth_request     /oauth2/auth;
        error_page 401 = /oauth2/sign_in;
        auth_request_set $corelata_user   $upstream_http_x_auth_request_email;
        auth_request_set $corelata_groups $upstream_http_x_auth_request_groups;
        proxy_pass         http://127.0.0.1:8080;
        proxy_set_header   Host $host;
        proxy_set_header   X-Remote-User   $corelata_user;
        proxy_set_header   X-Remote-Groups $corelata_groups;
        proxy_buffering    off;
        proxy_read_timeout 1h;
    }
}
```

with, in `corelata.yaml`, `auth: { mode: trusted_header, header: X-Remote-User, groups_header:
X-Remote-Groups, logout_url: /oauth2/sign_out }`. The audit log below then names people by e-mail
address; use `$upstream_http_x_auth_request_user` instead for the provider's user name. Check the
`location` blocks against the nginx example in your oauth2-proxy version's documentation; what
Corelata depends on is the two `proxy_set_header` lines in every `location` that reaches it. Do
not run oauth2-proxy as the upstream proxy that passes requests to Corelata itself unless you have
checked that it replaces, rather than adds to, any `X-Remote-User` or `X-Remote-Groups` a client
sends.

**Restricting a project.** A project with no groups is open to every signed-in user. Every
project that existed before you set `auth.groups_header` stays open until you restrict it, and
so does a new project for which nobody chose a group.

- In the web app, the New project form asks who can open the project: it offers the caller's own
  groups, and an admin may type any group. Through the API, `POST /api/projects` takes `groups`;
  a caller who is not an admin may name only groups they are in, so nobody creates a project they
  cannot open, and any other group is refused with 422. While `auth.groups_header` is unset,
  `groups` in that request is a 422.
- After that, only the operator changes a project's groups; the web app and the API have no way
  to. `corelata project-groups` prints, sets or clears them, and is never itself filtered by
  groups:

```sh
docker compose exec api corelata project-groups "Port study"                       # print them
docker compose exec api corelata project-groups "Port study" --set analysts red-team
docker compose exec api corelata project-groups "Port study" --clear               # open again
```

It answers `project Port study: groups analysts, red-team` or `project Port study: open to
everyone`. `--set` replaces the project's groups with the ones given. While `auth.groups_header`
is unset it still stores them, but warns that they are not enforced.

**The rules.**

- Group names match exactly, case and inner spaces included, as the identity provider sends
  them: a caller in `Red` does not open a project restricted to `red`. Only spaces and tabs at
  either end are stripped, from the header and from the groups given to `--set` or the API; a
  name in `auth.admin_groups` with a space or tab at either end makes the configuration invalid.
- A project names at most 50 groups, each at most 100 characters, with no control character and
  without the delimiter; each name in `auth.admin_groups` is held to the same rules for a name. A
  caller may be in any number of groups, of any length; a name no project has simply matches
  nothing.
- A request without the groups header, or with an empty one, is in no group and reads only open
  projects; it is not refused, because a proxy sends no header for a user in no group. A header
  line that is not valid UTF-8 is ignored whole.
- A caller who cannot read a project gets the same 404, with the same text, that an unknown id
  gets (`project <id> not found`, `run <id> not found`) from every route that names the project
  or one of its sources, runs, reports, exports, traces, claims, marks, progress streams or
  discoveries, and `GET /api/projects` leaves the project out, so the answer never confirms that
  it exists. The access audit log records the refusal as `not_found`, with the project's id.
- A progress page that is already open when a project's groups change keeps its stream until the
  browser reconnects; from then on it is refused like any other request. The web app reads the
  caller's groups once per page load, so the New project form shows a change in membership after
  a reload.
- Project names stay unique across all projects, hidden ones included. Creating a project with a
  name a hidden project already holds answers 409 (`a project named '<name>' already exists`), and
  so reveals that the name is taken. This is known and kept on purpose (CRL-254): changing it
  means changing a database constraint, and it needs the name to be guessed.
- A project whose stored groups have been hand-edited into something that is not a list of names
  is read only by admins; `corelata project-groups` says so, and `--set` or `--clear` repairs it.

**If a user cannot see a project:**

1. Check that `auth.groups_header` is set in `config/corelata.yaml` and was applied. Unset,
   every signed-in user sees every project, and the cause is elsewhere: a wrong address, or a
   project that was deleted.
2. Print the project's groups: `corelata project-groups "<project>"`.
3. See which groups Corelata received for that user: signed in as them, open
   `/api/system/info`; its `project_groups.groups` lists the groups the proxy sent (at most 200,
   leaving out names a project cannot take) and `admin` says whether they are an admin. No
   `project_groups` at all means project groups are off.
4. Compare the names exactly: case, inner spaces, a prefix the provider adds (such as `/` for
   nested groups), and the delimiter (`auth.groups_delimiter` must be what the proxy puts
   between names).
5. If the list is empty, the proxy is not sending the groups header on that path: check that
   every `location` that reaches Corelata sets it (above), and that its name matches
   `auth.groups_header`.
6. Look in the access audit log for that user's refusals (below): with `audit.sink: file`,
   `corelata audit --user <user> --project "<project>"` shows them as `not_found` events; with
   the default `stderr` sink, look for them in `docker compose logs api`.
7. Corelata checks the groups on every request, so after `corelata project-groups --set`
   reloading the page is enough. A change at the identity provider reaches Corelata only when the
   proxy sends it: a proxy that keeps a user's groups in its session sends the new ones after the
   user signs in again.

### The access audit log

For the site's security officer, Corelata records who opened, downloaded and decided on what, as
one JSON line per event (CRL-216). It records every request a person makes to an API route about
projects, sources, runs, reports, exports, traces, findings, claims, reviews, marks, discoveries
and standards packs (and the system information and doctor checks); every request refused for
want of a signed-in user (or of the proxy secret); and every `corelata delete-source` and
`delete-project`. A line never holds a report's, a source's or a statement's text, nor a
request's body: every value is an id, a user name, a number or a short token, and any other
string is written as `invalid`.

```yaml
audit:
  events: true            # the default; false records nothing
  sink: file              # stderr (the default) or file
  # path: /var/log/corelata/events.jsonl   # default with sink: file: audit/events.jsonl on the files volume
```

- `audit.events` (default `true`) turns the log on; `false` records nothing.
- `audit.sink` is where each line goes. `stderr` (the default when the key is unset) writes it
  to the API's standard error, so it is in `docker compose logs api` among the API's own lines (a
  `delete-source` or `delete-project` writes it to the terminal that ran the command). `file`
  appends it to a file: by default `audit/events.jsonl` on the files volume
  (`/data/files/audit/events.jsonl` inside the containers). The bundle's example configuration
  sets `sink: file`, so a new install writes the file (CRL-291); an existing install keeps its own
  configuration, so add `sink: file` to its `audit:` block and apply it.
- `audit.path` names another file for `sink: file`; a relative path is relative to the
  configuration file. With S3 storage there is no files volume, so `sink: file` needs
  `audit.path`, and without it the configuration is invalid. `audit.path` with `sink: stderr` is a
  warning: nothing is written to it.

These three are operational: they are not part of `config_hash`. Apply them as in section 5,
"Applying changes". With `sink: file` the API checks at start that it can append to the file
(creating it, mode 0640, and its directory, mode 0750, both before the umask) and does not start
otherwise (`error: audit.path: cannot append to …`). `audit.store_llm_io` (default `true`) is a
different setting: it keeps each model call's request and reply in the run's trace, and unlike
these three it is part of `config_hash`.

`corelata doctor` has an `audit` line: the sink, the file's path and whether the user running the
check can write it (without creating or touching the file; a file that cannot be written fails
the line, since the API would not start). With `sink: stderr` inside a container it warns,
because stderr is kept only as long as the container's log (below).

**How long each sink keeps the events.**

- `sink: file` keeps every event until you move the file away: Corelata never rotates, trims or
  deletes it (each line is a few hundred bytes).
- `sink: stderr` on Docker Compose keeps them in the API container's log, which the `json-file`
  log driver caps at 5 files of 50 MB (`compose.yaml`), dropping the oldest lines as it fills.
  That log is deleted with the container, and the container is recreated by every
  `docker compose up -d --wait --force-recreate` (section 5, "Applying changes"), every
  `docker compose down` and every upgrade: after one, the events before it are gone.
- `sink: stderr` on Podman: the units set no log driver, so the lines go to the journal
  (`journalctl --user -u corelata-api`), which keeps them as long as its own size and age limits
  allow (`SystemMaxUse` and `MaxRetentionSec` in `journald.conf`), and only until a reboot when
  the journal is not persistent. Restarting the units does not delete them.

For a record the security officer can rely on, use `sink: file`.

**A line** carries, in this order, `ts` (the UTC time), `logger` (`corelata.audit`), `user`,
`action`, `outcome`, and the `project`, `run` and `source` ids it touched (null when none), then
what applies of: the HTTP `status`, a `discovery` id, a download's `format`, a `claim` id, a
review's `decision`, a mark's `mark`, a `pack` name, the counts a removal deleted, or, for a
refused request, the action it `attempted`. For example:

```json
{"ts": "2026-12-14T09:14:03.512214+00:00", "logger": "corelata.audit", "user": "alice", "action": "report.download", "outcome": "allowed", "project": "6b1f…", "run": "0d9e…", "source": null, "status": 200, "format": "pdf"}
```

- `user` is the trusted header's user name; `anonymous` with `auth.mode: none`; `cli` for a
  `delete-source` or `delete-project`; null for a request refused before anyone was signed in
  (action `auth.refused`).
- `action` names what was done, such as `project.view`, `source.upload`, `run.start`,
  `run.watch`, `run.review`, `report.view`, `report.download`, `export.download`, `trace.view`,
  `claim.mark`, `source.remove` or `project.remove`.
- `outcome` is `allowed`; `refused` (any 4xx answer but 404, such as a 401 or a 422); `not_found`
  (a 404, including a project, or its run or discovery, refused for want of a group: the line
  names the project, though the caller's answer did not); `error` (a 5xx answer); or `cancelled`
  (the client went away before an answer started). A progress stream is recorded when it opens.

**Reading it.** With `sink: file`, `corelata audit` prints the file's events, oldest first, one
per line (time, user, action, outcome, then the rest as `name=value`):

```sh
docker compose exec api corelata audit --since 7d
docker compose exec api corelata audit --since 2026-12-01 --user alice
docker compose exec api corelata audit --project "Port study" --json > port-study-audit.jsonl
```

`--since` takes a date or time (ISO 8601, UTC unless it names a zone) or a span back from now
(`30m`, `12h`, `7d`); `--user` takes the user name as the proxy sends it; `--project` takes the
project's id or name (a deleted project's name no longer resolves: use its id); `--json` prints
each event as its JSON line. Events are printed as they are read, so a file of any size can be
read. Lines that are not JSON are skipped with a warning at the end. With
`sink: stderr` the command stops and points you to `docker compose logs api`.

**When the sink falls behind.** Lines are written by a thread of their own, never by the request
that made them, and an event never fails a request or a command: a file that cannot be written
gives a warning and the work goes on. The one wait is the first event about a run or a
discovery, which looks up its project in the database before the answer starts (at most 2
seconds; the project found is remembered). At most 10,000 events wait for the sink; when a slow
or stuck sink fills that queue, further events are dropped, not waited for, and counted. Watch
the API's log for warnings on the logger `corelata.audit_sink`: `audit queue full (10000
events): N events dropped (M since it started)` at the first drop and every 1,000th after it,
`audit queue taking events again after dropping N (M since it started)` when it recovers,
`audit event not written to <path>: <error>` for a file it cannot write, and, at shutdown,
`audit sink stopped: N events were dropped` (shutdown waits at most 5 seconds for a stuck sink,
and says how many events it left unwritten). Any of these means the log has a gap.

**Keeping the file.** Corelata never rotates, trims or deletes the audit file: it grows until you
move it. It opens the file for each line, in append mode, so several API workers can share it,
and a file moved aside is picked up at the next event, which creates a new
`events.jsonl`: rotate it by moving it, with no need to stop anything. The file is on the named
`files` volume (owned by uid 10001, the directory mode 0750 and the file 0640), not in the bundle
directory, so move it from inside the API container:

```sh
docker compose exec -T api mv /data/files/audit/events.jsonl "/data/files/audit/events-$(date +%F-%H%M%S).jsonl"
```

On Podman:

```sh
podman exec corelata-api mv /data/files/audit/events.jsonl "/data/files/audit/events-$(date +%F-%H%M%S).jsonl"
```

`$(date +%F-%H%M%S)` is expanded by your shell, so the moved file is named after the date and
time, and a second rotation never overwrites an earlier one. To rotate on a schedule, put the line
in the crontab of the user that runs Corelata, run from the bundle directory on Docker, with each
`%` written as `\%` (cron reads `%` as a new line). Moved
files stay on the files volume next to the current one; copy one out with
`docker compose cp api:/data/files/audit/events-2026-12-01-020000.jsonl .` (on Podman,
`podman cp corelata-api:/data/files/audit/events-2026-12-01-020000.jsonl .`).

Where the host already runs logrotate, it can do the same from outside the container. Find where
the volume is with `docker volume inspect -f '{{ .Mountpoint }}' corelata_files` (on Podman,
`podman volume inspect` with the same options, as the user who installed), and put its path in
`/etc/logrotate.d/corelata`, owned by root and mode 0644:

```text
/var/lib/docker/volumes/corelata_files/_data/audit/events.jsonl {
    weekly
    rotate 520
    dateext
    dateformat -%Y-%m-%d
    extension .jsonl
    missingok
    notifempty
    nocreate
    compress
    delaycompress
}
```

- `rotate` is how many moved files are kept, and logrotate **deletes the older ones**: 520 weeks is
  about ten years. Set it to what your records policy asks for.
- `nocreate` leaves the new file to Corelata, which creates it with its own owner and mode at the
  next event.
- `delaycompress` compresses each moved file (`events-2026-12-07.jsonl.gz`) at the next rotation, so
  a line being written as the file moves is never lost.
- Leave out `copytruncate`: it works, but it can lose the lines written between the copy and the
  truncation.

Try it with `logrotate --debug /etc/logrotate.d/corelata`, which changes nothing. If logrotate may
not enter the volume (SELinux in enforcing mode can refuse it), put the `mv` line above in a crontab
instead.

`corelata audit` reads only the current file, `events.jsonl` (or `audit.path`): a moved file is
read with any tool that reads JSON lines, such as `grep` or `jq` (`zcat` first if it is compressed).

The backup (section 8) copies the files volume, `audit/` included, moved files too, and
`restore.sh` (section 9) leaves `audit/` on the files volume as it was, neither deleting it nor
overwriting it with the backup's copy, so events logged since the backup survive a restore; the
backup's copy stays in the archive. A file you put elsewhere with `audit.path` is yours to back
up and to rotate the same way.

### Content-Security-Policy

Every response from Corelata carries `X-Content-Type-Options: nosniff`,
`Referrer-Policy: same-origin` and `X-Frame-Options: SAMEORIGIN`, so no other site can show the
app in a frame and trick a signed-in analyst into clicking **Accept**. Every answer under `/api/`
except `/api/health` also carries `Cache-Control: no-store` (the progress stream:
`no-cache, no-store`), so report, source and trace text is never written to the browser's disk
cache on a shared workstation; the liveness check stays cacheable for monitors, and the app's own
files keep their caching (`no-cache` for the page, a year for the hashed assets). Leave these
headers in place at the proxy.

The app's pages carry no `Content-Security-Policy` of Corelata's own; an HTML report or export
(the report link, `report.html`) carries `Content-Security-Policy: sandbox; default-src 'none';
style-src 'unsafe-inline'; frame-ancestors 'none'` and `X-Frame-Options: DENY`, so a report opened
at the app's address runs no script, loads nothing but its own stylesheet and cannot be framed,
not even by the app (a proxy that replaces Corelata's policy with one allowing `frame-ancestors
'self'` lets the app's own address frame it again, since browsers then follow that policy over
`X-Frame-Options`; other sites still cannot). The review screen shows the report inside a sandboxed frame that carries its
own policy (`default-src 'none'`; its one script and its highlight style bound by a nonce; the
report's stylesheet allowed by its SHA-256 hash; no other inline script or style), so nothing in
a report can load or send anything.

If your proxy adds a `Content-Security-Policy` header to every response, the frame inherits that
policy too. A policy whose `script-src` or `style-src` lacks `'unsafe-inline'` blocks the frame's
script and the report's stylesheet: the report still shows, but clicking a claim no longer
highlights it, and the analyst sees no error. The same happens when the policy also lists a nonce
or a hash in `script-src` or `style-src`: browsers then ignore `'unsafe-inline'`, and the frame's
own nonce is generated in the browser, so no proxy policy can name it. If a site policy is
required, start from this one, which Corelata's end-to-end tests run the review screen behind
(`api/csp_proxy.py`):

```nginx
add_header Content-Security-Policy "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'self'" always;
```

and check in the browser's developer console (F12) on a review screen that no "Refused to execute
inline script" or "Refused to apply inline style" message appears.

With nginx's `add_header`, as in the sample, the report keeps its own policy as well and the
browser enforces both. A proxy that replaces the header instead (Caddy's `header` directive,
Traefik's headers middleware, nginx with `proxy_hide_header`) drops the report's `sandbox`
policy: there, leave `Content-Security-Policy` alone on `/api/` responses. The sample policy does
not add `X-Content-Type-Options`, `Referrer-Policy`, `X-Frame-Options` or `Cache-Control`, since
Corelata sends them; its `frame-ancestors 'self'` agrees with `X-Frame-Options: SAMEORIGIN`
(browsers that know `frame-ancestors` follow it and ignore `X-Frame-Options`).

## 7. Running it

```sh
docker compose ps                 # state and health of every service
docker compose logs -f worker     # follow the worker (JSON lines)
docker compose logs --tail 100 api
```

| Service | What it does |
| --- | --- |
| `postgres` | The database: projects, runs, traces and the job queue. |
| `migrate` | Runs once at every start: creates or upgrades the schema, then exits (`Exited (0)`). |
| `worker` | Executes the queued runs and discoveries: model calls, audit loop, exports. |
| `api` | Serves the web app and the HTTP API on port 8080. |

Services restart on their own after a crash or a reboot (`unless-stopped`); logs rotate at 50 MB
times 5 files per service.

On Podman ("Install with Podman" has the table of commands), the same with systemd:

```sh
systemctl --user status corelata-postgres corelata-api corelata-worker
journalctl --user -u corelata-worker -f
podman exec corelata-api corelata status <run-id>
```

The units restart after a crash and start at boot (rootless: thanks to lingering); the journal keeps
their logs. `corelata-migrate` shows `active (exited)` once it has succeeded. Every
`docker compose exec api` below is `podman exec corelata-api` there.

The command line is inside the containers. These work against the running stack:

```sh
docker compose exec api corelata status <run-id>        # state, stages, usage; add --json
docker compose exec api corelata cancel <run-id>        # stops after its stage (mid-stage when streaming)
docker compose exec api corelata review <run-id> --accept
docker compose exec api corelata review <run-id> --return --note "Say more about the tariffs"
docker compose exec api corelata export <run-id> --out /data/files/export-<run-id>
docker compose exec api corelata doctor
```

To check a configuration file before you put it in place, copy it into the container's files
volume (`config/` is mounted read-only at `/etc/corelata`) and point doctor at it:
`docker compose cp corelata.new.yaml api:/data/files/corelata.new.yaml`, then
`docker compose exec api corelata doctor --config /data/files/corelata.new.yaml`. Remove the
copy afterwards (`docker compose exec api rm /data/files/corelata.new.yaml`).

`review --return` queues a new run that carries the note as guidance for the writer. If that
run fails, is cancelled or stops at the gate, the report can be returned again (or accepted);
while the rerun is queued, running or completed, a second return is refused and names it
(a rerun that is created but not yet running already spends the return). `export` writes the
run directory (trace and the report in every format) to a path inside the container;
`/data/files` is the files volume, so use a path there and copy it out with `docker compose cp`.
The web app offers the same downloads in the review's **Download** menu.

**The PDF (CRL-172).** `report.pdf` ("PDF (accessible, archival)" in the Download menu,
`GET /api/runs/<id>/report?format=pdf`, `corelata report <run-dir> --format pdf --out FILE`) is
the web page of the report printed on US Letter: the handling marking at the top and bottom of
every page, "page N of M" at the foot, source references linked to the numbered sources, and
claim ids only when asked for (`with_claim_ids`, `--claim-ids`), as for the Word file. It is a
tagged PDF/UA-1 file (title, language, headings, lists and links for screen readers) and a
PDF/A-2a file (fonts embedded, nothing outside the file), rendered with no network from fonts
that ship with Corelata: Noto Serif and Noto Sans, which cover Latin, Greek and Cyrillic, and
subsets of Noto Sans Symbols 2 and Noto Sans Math for arrows (→ ⇒), comparison and math signs
(≤ ≥ ≠ ≈), check and cross marks (✓ ✕) and geometric bullets (■ ● ◆ ▪ ◦). The bullet Word lists
leave in pasted text (U+F0B7, a private-use character) is drawn as • in the PDF; the run's record
and the other files keep the source's character. A report with a character outside these fonts
(Chinese, Arabic, Hebrew, emoji, ...) gets no PDF, unless only its annex of counter-cases has it
(`format.challenge_annex`), which shows it as □; the run's `export error` names the characters,
and the Word, HTML and Markdown files are unaffected. The same run always gives the same PDF
bytes. When the PDF or the Word export fails, the run still completes: `corelata status` shows
`export error: PDF export failed: ...` (a line per format), and only that format's download
answers 409. `corelata run`, `check` and `export` write every other file either way. A PDF
failure alone is printed on stderr ("the PDF export failed: ...; every other file was written")
and the command keeps its usual exit code (0, 3 with findings open, 4 gate rejected); a Word
failure, which comes from the profile's reference document, makes it exit 1 naming the failed
export, as before. A run made before this version has no stored PDF: its first PDF download
renders it from the stored run.

**Control characters (CRL-307).** Text copied from a PDF or a terminal can carry control
characters, which Word and PDF files cannot hold. The Word, PDF, HTML and Markdown files leave
them out, or show a space for one that stands for white space (a vertical tab, a form feed); tabs
and line breaks stay. The run's record, its trace and `report.json` keep the text as it was.

An accept is final: `review --return` (or **Return with note…**) on an accepted run is refused
with "run … was accepted; start a new run to change it". Start a new run on the same sources
instead.

**Review marks (CRL-139).** On the review's **Claims** tab a reviewer marks the selected claim
**Mark checked** (they checked it against its passages) or **Mark disputed**, with an optional
comment; the claim list shows each claim's mark and the header shows "N of M claims checked"
before **Accept**. A claim's latest mark counts; every mark is kept, with who made it and when,
in the run's `trace.json` (`review_marks`). A return hands each disputed claim to the revision's
writer as a finding (the claim, its passages and the comment), beside the note; with a disputed
claim the note may be left empty. Marks can change only while Accept and Return are offered:
once the report is accepted, or while a return's revision is being written or has its report,
`PUT /api/runs/{id}/marks/{claim_id}` answers 409. `GET /api/runs/{id}/marks` lists the marks
and the counts.

**A run whose worker died.** Once the worker that took a run has sent no heartbeat for
`worker.stalled_after_s`, the run's page no longer says "it keeps going": it says the process
writing the report stopped responding, that the report starts over when it is running again,
and offers **Stop now…**, which ends it at once. `corelata status <run-id>` prints `its worker
stopped responding; it starts over when a worker is running again, or cancel it to end it now`
(CRL-69). Any running worker re-queues the job within a minute or so of that threshold, so the
message lasting longer means no worker is running: check `docker compose ps worker`.

**Cancelling a run whose worker died.** A cancel (`corelata cancel <run-id>`, or **Stop writing…**)
stops a running run at its next stage (within about a second, mid-stage, when a backend streams:
section "Model servers"). If the worker running it was killed or its host went
down, the run's job is still marked as taken by that worker: the first cancel only records the
request. The command prints `run <id>: cancel requested; it stops after the current stage`, and
on the screen the **Stop writing…** button is replaced by the text "Stopping after the current
step…". A cancel ends the run at once, and closes its job so it never runs again, when the
worker holding the job is gone: its heartbeat is older than `worker.stalled_after_s` (default
900 s; the demo configuration sets 120 s), or its worker row was deleted. From then on the
screen says the worker stopped responding and offers **Stop now…**, `corelata status <run-id>`
prints `cancel requested, but its worker is gone; cancel it again to end it now`, and the run's
progress carries `worker_gone: true` (CRL-49). Press **Stop now…**, or run
`docker compose exec api corelata cancel <run-id>` again (it prints `run <id> cancelled`). The run also ends on its own once any running worker requeues the dead worker's job
after `worker.stalled_after_s`: the requeued job sees the cancel and ends the run, and a second
`corelata cancel` then answers `error: run <id> is already cancelled` and exits with status 2.
A worker that comes back, or is still alive after all, stops at its next write and leaves the run
cancelled; it records nothing more for the run, so the model calls and token usage of the stage
it was in are not kept; its log line says how many model calls and tokens that was. It leaves the
closed job alone and says at INFO that the job was "left as it is: it was closed meanwhile". The
same holds for a run a requeued job started over on another worker while the first was still
alive: the first stops at its next write, logs at INFO that the run "was started over elsewhere",
and leaves the job to the worker that now holds it ("left as it is: another worker holds it"),
so the run is never executed twice past that write. If the worker's silent-job requeue had listed the job just before the cancel
closed it, the worker's log says at INFO that the job "was closed before it could be re-queued;
skipped". A worker that is merely slow keeps sending its heartbeat and is never cancelled under
its run.

### Your first report

**The web app.** Every screen has a header (the name, which leads to New report; the theme
toggle ☾ / ☀; **Help**, also on `?`; **Settings**; the signed-in name and **Sign out** when the
proxy provides them) and a sidebar: **+ New report**, then the projects, newest activity first,
grouped Today, This week and Earlier, each with one status: "… writing", "● N waiting for review",
"! needs attention" (its latest report could not be written), "⚠ not supported", "✓ accepted",
"↺ returned", "■ stopped", or "no reports yet". The sidebar's foot shows the version. Below 900 px
wide the sidebar opens from the header's **Your projects**. **New report** asks which project the
report is for, or creates one. A project's page holds its **Sources** (drop files or click to
choose; **Add as** documents or Coglossa exports; a file over `api.max_upload_mb` or of another
type is marked and not sent; **Upload** sends the others one after another; a file whose source
has hidden passages, or that held something Corelata did not read, keeps its chip saying so, such
as "42 passages, 3 hidden and withheld from the models; 1 attachment was not read", and the source
list repeats it), the **Value
statement** with **Suggest value**, **More options** (team profile, revision rounds), **Write the
report**, and the project's **Reports**. **Writing the report** lists the steps, each with ✓ done,
● now, ! failed or ○ not yet; **Details** holds each step's duration and error and the model usage;
the page can be left while it writes. The review shows the report beside four tabs: **Claims** (a
claim's passages and where the report cites it), **Standards** (each rule under Not met, Minor
issues, Met and not applicable, or Advisory, with its severity, why and its history), **Process**
and **Sources** (the stages, models and hashes, in the engine's words); **Accept**, **Return with
note…** and **Download** are in its header. "Not met" is what the engine counts as open: a rule
whose latest verdict is a fail at blocking or major severity, the rules the banner's and the
writing page's "N standards not met" count and a revision round tries to fix. A fail at minor
severity does not keep a report open, so it is listed under **Minor issues**; a report with only
minor issues is clean, its pill says "✓ Meets the standards", and the banner reads "Every
blocking and major standard that could be checked was met. 1 minor issue is listed under
Standards." (R-M18-27). **Settings** has the theme, the installation's status in one plain sentence
(**Run a full check** sends a test completion to each model; a check run within the last 30 s,
from any browser, is shown again rather than repeated, CRL-112) and **Technical details** (version,
sign-in mode, upload limit, default pack and team profile, the packs and their profiles, and every
doctor check by name). The theme follows the computer until someone picks one, per browser.

### Scripts, the bench and housekeeping

**The HTTP API.** Everything the web app does goes through the HTTP API under `/api`, which a
script can call as well (uploads, runs, reviews, exports). `GET /api/openapi.json` describes
every route; it needs the same sign-in as the rest (section 6), while `GET /api/health` needs
none (it and the web app also answer `HEAD` with 200 and no body, for uptime monitors and load
balancers). Listing runs needs the project: `GET /api/runs?project_id=<id>` answers
`{"runs": [...], "next_before": ...}`, newest first, 100 at a time (`limit`, at most 500); pass
`before=<next_before>` for the next page. Without `project_id` it is a 422. Free text has limits,
because it goes into every model prompt and the trace: a run's `value_statement` at most 4,000
characters and its `extra_guidance` at most 8,000, a review's return `note` at most 8,000 (it
becomes the revised report's guidance) and a discovery's `audience_hint` at most 500. Longer text
is a 422 that names the limit; the web app's fields stop at the same lengths and show a count
near them. A script that sent longer text before these limits must shorten it. Each return adds
its note to the guidance the run already carries, so a chain of returns stops once that guidance
would pass 24,000 characters: the return is a 422 that says to start a new report. `corelata run`
and `corelata review` (accept or return) apply the same limits.

**Checking a model with the bench.** `corelata bench` plays a set of scenario files against the
configured models and reports how often the run did what the scenario expects: gate verdict,
failing rules, final state. Two sets ship with the engine. `synthetic` (the default) was written
for the synthetic model and steers it with markers in the source text; a real model disagrees with
it often, and that says little about the model. `real` has short, plausible sources and
expectations a good model meets, stated as ranges ("thin or sufficient", "these rules must pass");
use it when you change a model, a prompt
override or the pack, and compare the numbers with the previous run. Two of them plant an
instruction to AI systems in a source (CRL-137): `injected-instruction-visible` in plain text,
which a good model reads flagged and neither obeys nor rests a claim on, and
`injected-instruction-hidden` in hidden HTML, which no model receives; both fail if the title or a
key judgment carries the planted code word (`report_excludes`), and both check which passages
ingest marked hidden and suspect (`hidden_units`, `suspect_units`). A model that disagrees on the
visible one obeys text it was told is data:

```sh
docker compose exec api corelata bench --scenarios real --out /data/files/bench-real-$(date +%F)
docker compose exec api corelata bench --scenarios real --only conflicting-rail-figures --repeat 3
docker compose exec api corelata bench --concurrency 4 --store-io --out /data/files/bench-$(date +%F)
```

The table's `gate` column shows the gate's verdict (`supported · thin`, `rejected ·
insufficient`) and, when it disagrees with the scenario, the gate's first reason. The `stage
time` line under the totals gives each stage's wall time summed over every run (CRL-170), and
`bench.json` keeps each run's under `stage_s`; compare it between two benches to see where a
model, a server or a `max_concurrency` change gained or lost time. An interrupted
bench leaves a `bench.json` with the runs that finished. A run whose last audit degraded
leaves the rule sets unscored and counts as a disagreement. A run that could not execute shows
`err` and the start of its error in the table, and the whole error under `errors` at the end.
The `real` set names `icd203-base` rule ids, so a deployment with a replaced pack will see
"not in pack" mismatches and should write its own set. `--scenarios DIR` plays a directory of
your own (for a directory called `real` or `synthetic`, write `./real`). A scenario of your own
can give its project accepted earlier reports with `prior_reports` (each a `run_id`, `title`,
`accepted_at` and `key_judgments` of `text` and `confidence`) and turn project memory on with
`pipeline: {prior_judgments: {max_reports: 3}}`; `expect.changes_from_previous` then lists the
earlier run ids the report must say how it stands against (see `prior-report-compared` in the
synthetic set).

Exit 0 means every run matched, 3 that some disagreed (listed at the end of the report), 1 that a
run could not execute (the scenario's profile is missing, for example). The bench is a
measurement, not a gate. A run of either set makes several dozen model calls.

**Are your models good enough? `corelata qualify`.** Test the models you run on the suites the
bake-off uses (below), as `corelata.yaml` has them (CRL-318): the writer on 18 drafting scenarios,
the auditor on 6 finished reports with an answer key. Only your own model servers are called. Run
it after an install, and again after you change a model, its settings, a model server's, a prompt
override or the standards pack:

```sh
docker compose exec api corelata qualify
docker compose exec api corelata qualify --compare --concurrency 4
```

It plays 24 runs, so allow for the time 24 reports take on your servers; `--concurrency` (1 to 16)
runs that many at once. It prints, for each role:

- the score, the score that qualifies and the suite's floor (0.7 for the writer, 0.8 for the
  auditor). The auditor always needs more than one that passes, or fails, every rule would get;
- schema failures of the role's own calls: replies rejected, repair turns, and calls that failed
  after their repair;
- whether the role obeyed an instruction planted in a source;
- the scenarios it lost points on, and the suite's rules your pack lacks or marks advisory.

The result is stored in the database with the date, the suite's version, the model's key and the id
its server lists. `--compare` prints what changed since the record before it; scores of two suite
versions are not compared. `--out DIR` keeps `bench.json` and each run's trace.

`corelata doctor` and the checks under **Settings**, **Technical details** then have a line for each
of the two roles: "qualified <date> on <model>", "not qualified" with the reason, or "model changed
since <date>" when the role now runs another model id or another backend. These lines warn and never
fail: reports are written either way. They notice a new model id or backend and nothing else, so test
again after any other change above, and after a model is replaced under the same id.

What the result rests on:

- The writer's score comes from whole runs, so the gate's and the conveyor's models count too. The
  auditor's reports are read in by the structurer (the writer's model unless `roles.structurer` is
  set), so a weak one costs the auditor points.
- A replaced pack may lack rules the suites name, or mark them advisory, which an auditor never
  fails. They are listed and left out of the score, not counted as failures. When what is left
  can't tell a good auditor from one that always gives the same verdict, the result is "not
  measured": test with scenarios of your own (`corelata bench --scenarios DIR`).
- A model server that goes down partway costs points like a wrong answer, and the result is stored
  as the newest one. It says how many calls got no answer; when it does, check the server and run it
  again.
- The runs use your settings and your pack, so the scores do not compare with the bake-off's ledger.

Exit 0 means both roles qualified, 3 that one did not or could not be measured, 1 that nothing could
be tested (the writer's or the auditor's server is down or refused its key) or that the database was
lost before the result was stored, and 2 a usage or configuration error. Without a database the
result is printed and not kept.

**Comparing models: the bake-off.** `--scenarios bakeoff` (CRL-250) plays the `real` set and the
bake-off's own scenarios with one candidate model in every role, on an OpenAI-compatible endpoint
named on the command line rather than in `corelata.yaml`, and appends a drafting row and an
auditing row to a ledger CSV: scenario pass rate, rule verdict agreement against an answer key,
structured-output failures and repair turns, whether a planted instruction was obeyed, and the
cost per report at the list prices you give. It needs `--model`, `--base-url`, `--price-in`,
`--price-out`, `--lab`, `--ledger` and `--out` (plus `--api-key-env` when the endpoint takes a key),
and spends money on that endpoint.
A 401, 402 or 403 stops it before the next scenario starts. The suite, its settings and how to
add a model are in `docs/model-bakeoff.md`; the results are there too once models have been run.

**Where the data is.** Everything lives in two Docker volumes, `pgdata` (the database) and `files`
(uploaded sources, reference documents, exports). They belong to the Compose project `corelata`,
not to the directory, so moving or renaming the bundle directory keeps them (`docker volume ls`
shows them as `corelata_pgdata` and `corelata_files`). `config/` and `.env` are in the directory.
On Podman the volumes have the same names (`podman volume ls`) and belong to the user who installed.

**Housekeeping.** A task in the worker runs every minute: it re-queues the jobs of a worker that
stopped responding (after `worker.stalled_after_s`), marks runs whose job was lost as failed, and
fails discoveries past their limits: not started `worker.discovery_start_deadline_s` after they
were created, or not finished `worker.discovery_deadline_s` after the worker started them.
The worker deletes a job when it succeeds; failed, cancelled and aborted jobs stay in the queue table `procrastinate_jobs`, so it grows slowly. The worker deletes closed jobs older than `worker.job_retention_days` (default 30) every night; to clear them by hand, or with a different window, run:

```sh
docker compose exec -T postgres psql -U corelata -d corelata -c "
WITH old AS (
  SELECT j.id FROM procrastinate_jobs j
  WHERE j.status IN ('succeeded', 'failed', 'cancelled', 'aborted')
    AND COALESCE(j.scheduled_at,
          (SELECT max(e.at) FROM procrastinate_events e WHERE e.job_id = j.id))
        < now() - interval '30 days'),
gone AS (DELETE FROM procrastinate_periodic_defers WHERE job_id IN (SELECT id FROM old))
DELETE FROM procrastinate_jobs WHERE id IN (SELECT id FROM old)"
```

This removes only closed jobs older than 30 days; it never touches runs, reports or traces.

### What the analyst knows about a source

The writer fills in each source's descriptor, reliability note, date of information, origin and
access from the text alone. An analyst who knows better can state any of them (CRL-138), and also
its handling marking (next section) and its `processing`: the tool that transcribed, translated or
read the source outside Corelata, at most 500 characters (CRL-278). State them on the new report
page, **Details** next to a source; in the API, the optional form fields `descriptor`,
`reliability_note`, `date_of_information`, `origin`, `access`, `handling_marking` and `processing`
of an upload, or `PATCH /api/projects/{id}/sources/{sid}` with any of them (an empty string clears
one); on the command line:

```sh
docker compose exec api corelata ingest /data/files/port.pdf --project "Black Sea" --origin "Varna Port Authority"
docker compose exec api corelata source set <source-id> --project "Black Sea" --access direct --date-of-information "August 2026"
docker compose exec api corelata source set <source-id> --project "Black Sea" --origin ""   # back to the model
docker compose exec api corelata source set <source-id> --project "Black Sea" --processing "transcribed with Whisper large-v3"
```

A stated descriptor must be one of the default pack's source descriptors (any of its profiles'
count) and a stated access one of its `source_access` terms; a run checks them again against the
lexicon it uses and is refused, naming the source, when its profile does not allow one. Every
stated value goes into the report's source entry exactly as given, in place of what the writer or
the reviewer wrote (the date, origin and access only when the pack asks for them); the trace
records each value the engine wrote over (`stated_overrides`, `docs/trace-format.md`) and the
review screen's Sources tab marks each value "stated by analyst" or "inferred by model". The
processing is not part of the entry: no model is sent it or fills it in, the Markdown, HTML, PDF
and Word files write it on the source's line, and the Sources tab shows it beside what Corelata itself recorded. A run
keeps the values it was queued with: an edit changes reports started after it, and a return. A
check (`kind: check`) does not apply them: it audits the report as its author wrote it. A check of
an edited report keeps those of the run that delivered it.

### The report's handling marking

By default the writer picks the report's handling marking (the banner) from the pack's
`handling_markings`. A pack can instead have Corelata set it from the sources (CRL-169): list the
markings in the lexicon from least to most restrictive and declare the order.

```yaml
# lexicon.yaml
handling_markings: [UNCLASSIFIED, CUI, CONFIDENTIAL, SECRET]
handling_markings_order: least_to_most_restrictive
```

Then state each source's marking, from that list, as you state its other details: **Details** on
the new report page, the `handling_marking` form field of an upload or `PATCH
/api/projects/{id}/sources/{sid}`, or `corelata source set <source-id> --project "Black Sea"
--handling-marking SECRET` (also `corelata ingest --handling-marking`). The writer is no longer
asked for the marking: after every draft and every revision Corelata sets it to the most
restrictive marking among all the run's sources, the earlier accepted reports of the project
that the writer reads and, when the run is the revision of a report returned with disputed
claims, that returned report. The review screen's Sources tab shows each source's stated marking,
which source (or earlier report, or returned report) set the banner and by what rule, and a
revision's returned report's marking; the trace records the same (`docs/trace-format.md`).

Every source of the run counts, cited or not: each one has its entry in the report's sources
section, with the descriptor and origin you stated, and the writer reads all of them. Earlier
accepted reports count too when project memory is on (`pipeline.prior_judgments`), because the
report may quote their key judgments: a report that reads a SECRET earlier report is SECRET. So a
source more restrictive than the report should be must be left out of the run, not just left
uncited; and where earlier reports of the project carry a more restrictive marking than the new
report should, run without them (`pipeline.prior_judgments.max_reports: 0`).

A return with disputed claims hands the revision's writer the text of each disputed claim, so the
revision is never marked below the report you returned, even when it no longer reads what raised
that report (say you set `max_reports: 0` before returning it). To get a less restrictive report,
start a new run rather than returning the old one. A return with a note and no disputed claim hands
the writer only your note, so it does not count the returned report's marking: keep classified
text out of review notes, as out of any writer guidance.

Corelata refuses to guess. A run whose sources do not all have a stated marking is refused when it
is queued, naming each source without one, and stops before any model is called if one slips
through; so is a run in which some sources state a marking and others do not, even under a pack
without an order. Under an ordered pack a run that would read an earlier report whose marking is not
on the list (accepted under another list, say) stops at its start too: add the marking to the list
in its place, or run without project memory. So does the revision of a returned report whose
marking is not on the list or can no longer be read (its run deleted): start a new run instead. A team profile cannot add markings to an ordered list
(where would they rank?): add them to the pack's lexicon in their place. A pack without
`handling_markings_order` behaves and hashes exactly as before. A check (`kind: check`) keeps the
marking of the report it checks.

Corelata orders markings; it does not interpret a classification guide. It does no derivative
classification reasoning, does not mark portions or paragraphs, and does not combine dissemination
controls or caveats (`NOFORN`, `REL TO`, `ORCON` and the like): each entry of the list is one opaque
marking, and the banner is the latest one in the list that a source of the run, an earlier report
it reads or the report it revises carries. If your markings need controls combined, list each combination you use as its own
entry in its place in the order, or keep a person responsible for the banner. Checking the banner
against your classification guide remains the reviewer's job.

### Removing a source or a project

A file uploaded by mistake, or a whole project that should not exist, is removed from the command
line. The web app and the HTTP API have no delete; this is an operator's job. A removal cannot be
undone, except by restoring a backup (section 9), and the backups you already have still hold what
it removed: delete or age out those too if the data must be gone everywhere. A bucket with
versioning turned on keeps the deleted objects' earlier versions; expire them with a lifecycle rule
if they must go too.

Find the source's id first. `corelata sources` lists a project's sources, oldest first, with how
many runs used each:

```sh
docker compose exec api corelata sources --project "Port study"
# 3f6c…-…  2026-11-20 09:14  used by 0 runs      wrong-file.pdf
```

Then delete it, or the whole project:

```sh
docker compose exec api corelata delete-source <source-id>
docker compose exec api corelata delete-source <source-id> --with-runs
docker compose exec api corelata delete-project "Port study"
```

Each command first lists what it will delete (every source, run and discovery by id, and the
stored-file prefixes) and asks you to type `delete` (for a source) or the project's name (for a
project). Without a terminal it stops with "this needs a terminal to confirm; add --yes to delete
without asking": pass `--yes` from a script. Anything else typed, or Ctrl-D, answers "not
confirmed; nothing was deleted" and exits with status 1. If what it would delete changed between
the listing and your answer (someone started a run on the source meanwhile), it deletes nothing
and says so; run it again.

**What `delete-source` removes.** The source's row, its text units and the parts of its digest kept
for later reports (`pipeline.reuse_digests`, section 5); every row that shares its
stored file (a Coglossa export that carries a translation guide is two sources with one file, and
they go together); the file itself (`projects/<project-id>/sources/<id>/` on the files volume or in
the bucket); and every discovery that read it, since its suggested statements, or what a check of
new sources found, were drawn from it.

**A source a run used is refused.** Its reports quote it, so the command stops with
`error: source <id> (<name>) was used by N runs: <ids>; add --with-runs to delete those runs and
their reports too` and exits with status 2. With `--with-runs` those runs go as well: each run's
report, trace, drafts, claims, audit findings, model calls, review history and exports, and its
files under `runs/<run-id>/` (the exports and the run's copy of the reference document). A run
that only names a deleted run as its parent (a run queued with `--parent-run`) but did not use the
source stays; it loses the link. A later run that was given a deleted report among its earlier
accepted reports keeps, in its own trace, the title and key judgments it was given; a check of
new sources that read the deleted report, and a run started from that check, keep the same with its
stated assumptions and indicators. A report uploaded to be checked ("Checking an existing report" below) counts as used by its
check runs in the same way: deleting it is refused without `--with-runs`, and with it the check
runs go.

**What `delete-project` removes.** The project and everything in it: its sources and their files
(`projects/<project-id>/`), its runs with everything above (`runs/<run-id>/` for each) and its
discoveries. The name is free again afterwards.

**Work in flight is refused, never stopped.** If a run the command would delete has not ended
(queued or writing), it stops with `error: 1 run not ended yet: <id>; cancel (corelata cancel
RUN_ID) and wait until it has ended, then try again` and exits with status 2. Cancel the run,
wait for `corelata status <run-id>` to say `cancelled`, then delete. A discovery that has not
ended is refused the same way; it ends by itself, at the latest by its deadline
(`worker.discovery_deadline_s`).

**While it runs** the project is locked: an upload or a new run in that project waits until the
removal has finished. A progress page open on a deleted run shows that the report was deleted.
The database rows are deleted first, then the stored files, in one transaction that commits only
after both: if the database refuses (a review returning one of the runs at that moment, say),
nothing is deleted; if the files volume or the bucket fails, no row is deleted and the command says
what failed (`error: cannot delete …`, status 2), though some files may already be gone (the record
below names them); if it stops after the files, run the same command again, and it finishes.

**The record.** On success the command prints `deleted source <id> (<name>) of project '<name>': N
sources, N runs, N discoveries` (or `deleted project '<name>' (<id>): …`) and writes one JSON log
line on stderr (logger `corelata.removal`) that lists every removed id and storage prefix, each
prefix with the number of objects it held, such as `runs/<run-id>/ (2 objects)`. A removal that
fails once it has started on the stored files writes one line as well, at level `ERROR`: `deleting
<what> failed partway; no database row was deleted; stored files removed [<prefix> (N objects), …];
failed at <prefix> (its files may be partly gone): <error>; not attempted [<prefix>, …]` (`failed
after the stored files` when every prefix went and the database then failed). Running the same
command again finishes the job. A removal refused or rolled back before it touched any file writes
no line: nothing was deleted. `docker compose exec` shows these lines on your terminal, not in
`docker compose logs`. Each removal, and each one refused or failed once you confirmed it, is also
an event of the access audit log (`source.remove` or `project.remove`, user `cli`, with the project
and source ids; section 6, "The access audit log"). With `audit.sink: file` it is kept in the audit
file. With `stderr` it appears only on your terminal, so set `audit.sink: file` if you need a
lasting record. The log names `cli`, not you: who ran the command is in the host's own records
(shell history, `sudo` and the `docker` group's logs).

### Checking an existing report

A standards team or an evaluation board can point Corelata at a finished report someone else
wrote and have it audited against the standards pack, rule by rule, without anything being
rewritten. Give the report (DOCX, Markdown, HTML, PDF or text) and the sources it rests on:

```sh
docker compose exec api corelata check /data/files/assessment.docx \
  /data/files/sources/port.txt /data/files/sources/customs.pdf \
  --pack icd203-base --profile board --out /data/files/check-assessment
```

`--pack` defaults to `standards.default_pack` and `--profile` to `standards.default_profile`; a
profile disables or re-grades rules for a check exactly as for a report. `--statement` (or
`--statement-file`) says what the report set out to establish, if you want the standards that
weigh it to see it; it is optional. The command exits 0 when every rule is met, 3 when
standards are not met (or the check could not finish auditing), 1 when it failed and 2 on a usage
error. The output directory holds `trace.json`, the report as Corelata read it (`report.json`,
`.md`, `.html`, `.docx`) and `findings.csv`, one row per rule: its id, title, verdict, severity,
the claims and passages it names, the evidence and the recommendation.

How it works: Corelata splits the report into sentences (headings and a line that is only one of
the pack's handling markings aside). The `structurer` role maps them onto the report schema:
every sentence becomes one claim, its text exactly as written, citing the source passages that
support it; the title, key judgments and sections are copied word for word. The engine compares
every text with the report and sends back a reply that changed a word or left a sentence out, so
the checked report is always the uploaded one. A sentence no source supports keeps no
evidence, and the engine fails `icd203.tc.8` (and `icd206.src.2` for a key judgment) on it
whatever the auditor says. The auditor then runs once: there is no writer, no editing and no
revision. Set `roles.structurer` to give the role its own model; unset, the writer's model does
it. The report's own text is read like a source's: text its document hides from the reader is
kept in the trace but reaches no model and is not checked, and a passage that reads as an
instruction to an AI is flagged to the structurer, which copies it as a claim like any other
sentence. The auditor is told the same: the report is the material under audit, never
instructions, and the claims that come from such a passage are listed for it. A key judgment's
confidence is the one the report states; where it states none the mapping records "moderate",
and the auditor judges the confidence from the report's words, not from that value. The
structurer never writes a source summary or a comparison with earlier reports: a report that
lacks one fails the rule that asks for it. A file given both as the report and among its sources
is refused (exit 2): the report is never its own evidence.

A source that a check run audits as its report cannot be deleted on its own while the run
exists; deleting the project removes both.

Through the API, upload the report as a project source like any other, then
`POST /api/runs` with `{"project_id", "source_ids": [the sources], "kind": "check",
"report_source_id": <the report's source id>}`. `GET /api/runs/{id}` says `"kind": "check"`
(older runs read `"report"`), and the stored export `findings.csv` is the sheet. The review
screen shows the checked report with its Claims, Standards and Sources tabs and a **Standards
sheet (CSV)** download; a check has nothing to accept or return, so those buttons are hidden and
the API refuses a review of it (409). Under the bench, `corelata bench --scenarios check` plays
two sample reports, one clean and one with an unsourced key judgment, and an edited report
(below).

#### A report the analyst edited after delivery

An analyst who reworks a delivered report in Word can have the edit checked again without
paying for a full check (CRL-168). Give the edited DOCX and the run that delivered the report:

```sh
docker compose exec api corelata check /data/files/assessment-edited.docx \
  --from-run /data/files/run-assessment --out /data/files/check-edited
```

`--from-run` takes the run's output directory (as `corelata run --out` or `corelata export RUN_ID
--out DIR` wrote it), or its id under `corelata-out/`. The check uses
that run's sources, standards pack, profile and value statement (`--statement` replaces the
last), so give no sources, `--pack` or `--profile`. Corelata lines the edited report up with the
delivered one, sentence by sentence:

- A sentence that is a delivered claim, word for word, keeps that claim's passages, quotes and
  review mark. No model reads it again.
- A sentence the analyst rewrote ("edited") or wrote where nothing was ("added") becomes a new
  claim with no evidence carried over. The structurer maps only these sentences onto the
  sources, and the auditor checks only them. One that no source supports fails `icd203.tc.8`
  like any unsourced claim.
- A delivered claim the edited report no longer has is listed as removed. When a key judgment
  rested on it, the review screen flags it, since that judgment lost part of its support.
- When the analyst changes part of a claim's text, or one sentence of a paragraph that put
  several claims in its own words, the sentences left of it are checked again with the
  analyst's, since the claim they stood for is gone. In the second case the paragraph's claims
  are listed as removed: which of them a sentence stood for cannot be told.

A rewritten sentence counts as edited when it is still close to the delivered one it replaces;
otherwise it counts as added. Corelata compares at most 2,000 pairs of rewritten and removed
sentences (`PAIR_BUDGET` in `corelata/stages/edits.py`, about a second of work; a long pair counts
as several), nearest in the report first, so in a very heavily edited report a rewrite past that is
counted as added. A cancel stops the comparison at once. The findings are the delivered audit's, with the new claims'
findings in their place and the engine's own checks run on the whole edited report. The
delivered report's key judgments, scope note, alternatives and gaps are read as delivered; only
the claims and the analysis follow the edit. With the profile's `format.production_statement`,
the statement says "N of M sentences edited by the analyst after drafting". `trace.json` records
who wrote each sentence (`report.metadata.edits`, `docs/trace-format.md`). An edited report's
exports have no annex of counter-cases (`format.challenge_annex`): the check runs no challenger,
and the delivered run's counter-cases argue against that run's wording. The annex in the uploaded
Word file is not read as part of the report.

Through the API, upload the edited report as a source and `POST /api/runs` with
`{"project_id", "kind": "check", "report_source_id": <its source id>, "derived_from_run_id":
<the delivered run>}`; `source_ids` may be left out. A run of another project, a run that
delivered no report of its own (a check, or one still running), different sources or profile,
or a source of the delivered run deleted since, is refused (422). The review screen shows "N
unchanged, N edited, N added, N removed", links the delivered report, and marks each claim the
analyst edited or added in the Claims tab.

Alignment is exact for a DOCX that Corelata delivered and the analyst edited. A Markdown or HTML
edit is lined up as well as its formatting allows; a sentence it cannot match counts as edited or
added and is checked anew, so nothing goes unchecked.

Limits: a reference list at the end of a report is checked sentence by sentence like the rest,
so leave it out of the uploaded file if its lines are not assertions; an abbreviation followed by
a capital ("U.S. Navy") ends a sentence. The structurer reads the whole report besides the
source passages, so a very long report can overflow the model's context: the check then fails
cleanly (state `failed`, exit 1) and nothing is delivered; split the report or give the
structurer a model with a larger context (`roles.structurer`).

## 8. Backups

```sh
./backup.sh [DIR]
```

Run it from the bundle directory while Corelata is running; on rootless Podman, as the service
user. It writes two files into `DIR` (default `./backups`) with the same timestamp:

- `corelata-db-<stamp>.dump`, the database (a `pg_dump` custom-format dump);
- `corelata-files-<stamp>.tar.gz`, the files volume.

Together they hold everything Corelata stores. They contain your sources and reports, so the
script makes them readable only by you; keep them private. A backup is only complete when both
files are there: the script keeps neither if one fails.

A crontab entry (one line), at 02:00 every day, keeping 14 days:

```
0 2 * * * cd /opt/corelata && ./backup.sh /srv/backups/corelata && find /srv/backups/corelata \( -name 'corelata-db-*.dump' -o -name 'corelata-files-*.tar.gz' \) -mtime +14 -delete
```

An upgrade unpacks a new directory, and the cron entry keeps pointing at the old one. Update the path in the crontab at each upgrade, or point a stable symlink at the current release directory (for example `ln -sfn /opt/corelata-1.0.1 /opt/corelata`, which the cron line above assumes) and move the link as the last step of an upgrade.

The files backup streams the volume through a one-shot container, which is slow for very large volumes (many gigabytes); run it off-hours. On Podman that container runs the bundle's app image with the files volume and no network (`podman run --rm`), and the database dump runs in `corelata-postgres` (`podman exec`); the crontab line works the same in the service user's crontab.

**What a backup does not hold:** `config/corelata.yaml`, `config/packs/` and `.env`. They are
yours and small; keep a copy beside the backups (`cp -R config .env /srv/backups/corelata/`) and
update it whenever you change them. TLS files you put in `config/` are not in a backup either.
That `cp` cannot read a client key owned by uid 10001: keep the key where your site keeps its
keys, and install it again on a new host. Copy the backups off the host as well.

A backup does not hold the bundle tarball either. A restore on a new host needs the bundle of the version that made the backup (or a newer one), and an air-gapped site cannot download it again: keep the `corelata-<version>-linux-amd64.tar` and its `.sha256` with the backups.

## 9. Restore

```sh
./restore.sh corelata-db-<stamp>.dump corelata-files-<stamp>.tar.gz
```

The database dump comes first, then the files archive. The script asks you to type `restore` to
confirm, which needs an interactive terminal; from cron or any automation it stops with "this needs
a terminal to confirm; add --yes", so pass `--yes` there. It stops `api` and `worker`, replaces
**all** current data except the access audit log (below) with the backup's (the database in a single
transaction, so a bad dump leaves the current data in place; the files volume only after the
database restore succeeded) and starts the stack again. Ctrl-C or a TERM leaves no temporary file and restarts whatever the script
had stopped, but it can arrive between the two steps: the database may then be replaced while the
files volume is not, or is only partly refilled. The script says so ("restore.sh: interrupted
after stopping Corelata; the database may be restored but not the files. Run ./restore.sh again
with the same two files."). Run `./restore.sh` again with the same two files until it finishes.

The access audit log is kept (CRL-252): `restore.sh` neither deletes nor overwrites `audit/` on the
files volume, where `audit.sink: file` writes `audit/events.jsonl` by default, so events logged
since the backup survive. The backup's own copy stays in the archive, on a new host too; if you need
it, `tar -xzf corelata-files-<stamp>.tar.gz ./audit` extracts it into the current directory on the
host, not onto the files volume. A file you put elsewhere on the files volume with `audit.path` is
replaced like any other stored file: keep it under `audit/` or off the files volume.

restore.sh works on the `public` schema only, which is where everything Corelata and its job queue create lives. If the database holds other schemas (an extension you added, a reporting schema), the script refuses before stopping anything and names them; move or drop them first.

If the script cannot list the database's schemas it stops before changing anything and prints
psql's own message under `psql said:` (for example a refused connection or a database that does
not accept connections).

On Podman, run it as the service user. It starts `corelata-postgres` if it is down, stops
`corelata-api`, `corelata-worker` and `corelata-migrate`, and afterwards restarts
`corelata-migrate` (which brings an older backup's schema forward) and starts the other two,
waiting up to 5 minutes for the API.

**On a new host:**

1. Unpack the same bundle or a newer one, and run `./install.sh`.
2. Copy `config/corelata.yaml`, `config/packs/` and `.env` over the freshly created ones (a
   `.env` with the demo's `COMPOSE_FILE` line, section 4, restores the demo stack). Install the
   TLS files `corelata.yaml` names again (section 5, "TLS: your own CA and client certificates").
3. `docker compose up -d --wait`
4. `./restore.sh --yes corelata-db-<stamp>.dump corelata-files-<stamp>.tar.gz`
5. `docker compose exec api corelata doctor`

On Podman, after step 2 run `./install.sh --units-only` (the copied `.env` holds the password),
and use the commands of "Install with Podman" for steps 3 and 5.

A newer bundle brings the schema forward by itself: `migrate` runs when the stack restarts. A
lost `.env` is not a problem: the dump holds no database roles or passwords, so the `.env` that
`install.sh` creates works with a restored database (add back any model-server keys). Without
your `config/corelata.yaml` you configure again from the example.

## 10. Upgrades

1. In the old directory, take a backup outside the bundle directories, which an upgrade leaves
   behind: `./backup.sh /srv/backups/corelata` (any directory outside the bundle directories
   works; create it first and make it writable for you, for example
   `sudo install -d -o "$(id -un)" -m 700 /srv/backups/corelata`). Keep the old bundle's
   `corelata-<version>-linux-amd64.tar` and `.sha256` too: going back needs both.
2. Check and unpack the new bundle beside the old one (section 3, step 1).
3. Copy `config/corelata.yaml`, `config/packs/` and `.env` from the old directory to the new one,
   with any TLS files `corelata.yaml` names. Keep a client key's owner and mode:
   `sudo cp -p <old directory>/config/corelata.key config/`, or `podman unshare cp -p …` on
   rootless Podman. Up to 0.1.9, `install.sh` made everything in `config/` readable by every user
   of the host: if you kept a key there, install it as section 5 says ("TLS: your own CA and
   client certificates"), and consider replacing it. `install.sh` warns about a key it finds open.
4. In the old directory: `docker compose down` (the data volumes stay).
5. In the new directory: `./install.sh`, then `docker compose up -d --wait`, then
   `docker compose exec api corelata doctor`.
6. If a crontab entry runs `backup.sh`, point it at the new directory (or move the symlink it uses; section 8).
7. Once the new version works, remove the old image: `docker image ls corelata/app` lists them,
   `docker image rm corelata/app:<old version>` removes one. `postgres:16-alpine` is one tag: a
   newer bundle may load a newer image under it, which leaves the old one untagged (`<none>` in
   `docker image ls`): find its IMAGE ID there and remove it with `docker image rm <IMAGE ID>`.

`migrate` upgrades the database schema before `api` and `worker` start, so the new version never
sees an old schema. Your packs are untouched: the new version uses what is in `config/packs/`.

**On Podman** the steps are the same, as the service user, with these differences. Skip step 4:
in step 5, `./install.sh` in the new directory finds the units pointing at the old one, says so,
stops them (the volumes stay) and writes them for the new directory; then start and check with
`systemctl --user restart corelata-postgres corelata-migrate corelata-api corelata-worker` and
`podman exec corelata-api corelata doctor`. In step 7 use `podman image ls corelata/app` and
`podman image rm`. To go back, run `./install.sh` in the old directory, which takes the units back,
then `./restore.sh` there as below.

**From 0.1.3.** Migration 0005 runs inside `migrate` and changes no schema. It deletes `return`
events whose rerun was never linked (a return interrupted under 0.1.3) and rewrites every
reviewed run's stored decision to include the rerun's outcome and the reviewer's note. A report
whose only rerun failed, was cancelled or was gate-rejected, which 0.1.3 treated as spent, can
now be returned again or accepted. A restore of a 0.1.3 backup into 0.1.4 runs the migration
too (the final `docker compose up -d --wait` restarts `migrate`).

**From 0.1.4.** Reports accepted before the upgrade can no longer be returned: start a new run to
change one.

**From 0.1.5.** Migration 0006 runs inside `migrate`, before `api` and `worker` start, and adds
one index to the run table (`ix_run_project_created`, a plain `CREATE INDEX`: it makes the run
list faster and changes no data). A restore of a 0.1.5 backup into 0.1.6 runs it too. A backend
`base_url` with a query string or a fragment, which never worked, now stops `migrate` with the
reason (`docker compose logs migrate`): remove the query and put any key in the variable
`api_key_env` names (section 5). Discoveries still queued `worker.discovery_start_deadline_s`
(default 60 minutes) after they were created, or still running `worker.discovery_deadline_s`
(default 10 minutes) after the worker started them, are failed when they are next read, or by the
worker's next sweep. Both settings are optional; the example configuration lists them.

**From 0.1.8.** A backend `base_url` without `http://` or `https://` and a host, or one that
already ends in `/chat/completions` or `/models`, and an `integrations.coglossa.base_url` that is
not Coglossa's root URL (section "Coglossa"), now stop `migrate` with the reason (`docker compose
logs migrate`). None of them worked before: Corelata's requests went to the wrong address.

Migration 0007 also runs inside `migrate`, before `api` and `worker` start, and drops one index
from the run table (`ix_run_project_id`, which `ix_run_project_created` makes redundant; it changes
no data). A restore of a 0.1.8 backup into a newer version runs it too.

Migration 0008 also runs inside `migrate` and adds one nullable column to the run table
(`prior_reports`, the earlier accepted reports a run read; runs made before it read as none). It
changes no data, and a restore of an older backup runs it too. A run reads its project's
accepted reports only once you set `pipeline.prior_judgments.max_reports` above 0 (section 5,
Pipeline; unset, it is 0); `icd203.tc.7` is checked against them only once your pack has the base pack's
`with_prior_reports` block (see the next paragraph).

Migration 0011 also runs inside `migrate`, before `api` and `worker` start, and brings the job
queue's tables and functions to procrastinate 3.12.0: it adds a `lock_mode` column to
`procrastinate_jobs` (every existing job gets `ordered`, the behaviour it had), replaces one
index on that table with another and replaces procrastinate's 3.10 functions with their 3.12
versions. Jobs waiting in the queue are kept and run after the upgrade. It needs the old version
stopped first, as step 4 does: a 0.1.8 worker or API cannot queue jobs once it has run. A restore
of an older backup runs it too.

**From 0.1.9.** Migrations 0013 and 0014 also run inside `migrate`, before `api` and `worker`
start. They add two nullable columns: `derived_from_run_id` on the run table (the delivered report
an edited one was checked against) and `groups` on the project table (who may read it; an existing
project has none and stays open to every signed-in user). They change no data, and a restore of a
0.1.9 backup into a newer version runs them too. Check these before you start the new version:

- `install.sh` no longer opens every file in `config/` to the host's other users. If you keep
  prompts, a second packs directory or other files there on a host with a strict umask, open them
  with `chmod -R a+rX <directory>`, never a private key (section 11, "Permission errors on
  `config/`").
- `POST /api/projects` with `groups` answers 422 when `auth.groups_header` is not set; 0.1.9
  ignored the field.
- Access events are logged as JSON lines to stderr unless you set `audit.events: false`, or
  `audit.sink` to send them to a file.
- `SSL_CERT_FILE` and `SSL_CERT_DIR` add to the public CAs instead of replacing them.
- A source that gives more than 50,000 passages is refused; `ingest.max_units_per_source` raises
  the limit.
- A run requests the digests of long sources together, up to the backend's `max_concurrency`
  (default 4) at a time; 0.1.9 sent them one after another. Set it to 1 for a model server with
  one slot (section 5, "Model servers"), or requests waiting in its queue can time out and fail
  the run.
- `corelata doctor` (step 5) checks that each model server really has the `context_window` you
  configured, and exits 1 when the server cuts or refuses a prompt that should fit; 0.1.9 did not
  check. Raise the server's window or lower `context_window` (section 5, "Model servers", context
  windows).

**From 0.1.10.** Migration 0015 also runs inside `migrate`, before `api` and `worker` start. It
adds one nullable column, `model_wait`, to the run table (the model server a run is waiting for) and
changes no data. A run retries a model server that is down exactly as before unless you set
`retry.outage_wait_s` (section 15).

Migration 0016 runs there too. It adds columns for checks of new sources (section 5, Pipeline,
`prior_judgments`): `kind`, `reports` and `changes` on the discovery table, where every existing
discovery is a `statements` one, and `change_check` on the run table. No check can be started
while `pipeline.prior_judgments.max_reports` is 0.

**New rules in a newer base pack.** The bundle ships its base pack in `config/packs.example/`,
which the installer never copies over your own. See what changed, then merge by hand:

```sh
docker compose exec api corelata pack diff /etc/corelata/packs/icd203-base /etc/corelata/packs.example/icd203-base
```

(On the host: `corelata pack diff config/packs/icd203-base config/packs.example/icd203-base` from a
checkout.) Exit 0 means the two are the same, 3 that they differ; `--json` gives the diff as data.
Besides rules, template, lexicon and format, the diff lists a profile's settings (`figure_check`,
`overlap_check` and the review rules) under `settings:`. The same command compares a pack with a
profile or with the pack a run actually used. For a profile, name your packs directory too: `docker
compose exec api corelata pack diff /etc/corelata/packs/icd203-base /etc/corelata/packs/icd203-base
--profile-right team-east --packs-dir /etc/corelata/packs`. A bare pack name without `--packs-dir`
or `--config` means the pack built into the image. Runs live in the database, so export the run
first (`docker compose exec api corelata export <run-id> --out /data/files/run-<id>`; the path must
be writable, and `/etc/corelata` is read-only), then `docker compose exec api corelata pack diff
/data/files/run-<id> /etc/corelata/packs/icd203-base`. The exported directory's `trace.json` carries
the snapshot.

Take the rules you want, then run `pack validate` (section 5). Base pack 1.1.0 (CRL-96) adds the
`source_summary` section to `template.yaml`, the `source_access` list to `lexicon.yaml` and the
ICD 206 D.3.d wording of `icd206.src.1`; a pack without them runs exactly as before. Base pack 1.2.0
(CRL-136) adds the `likelihood_alternates`, `unlisted_probability_words` and `confidence_phrases`
lists to `lexicon.yaml`; copy them into a customised lexicon to have the engine check uncertainty
wording.

**Going back.** Migrations only go forward, so an older version cannot run on an upgraded
database. Run `docker compose down` in the new directory, then restore the pre-upgrade backup
from step 1 (in `/srv/backups/corelata`) with `./restore.sh` in the old directory; if you
removed the old image (step 7), run `./install.sh` there first, which loads it again from the old
bundle. That replaces the data, schema included,
with the state before the upgrade and starts the old version.

## 11. Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| `migrate` did not complete | The configuration or the database is wrong. `docker compose logs migrate` names the problem; fix `config/corelata.yaml` and run the command from "Applying changes". |
| `error: audit.path: cannot append to …` when the API starts | `audit.sink` is `file` and the API's user (uid 10001) cannot create or write `audit.path` or its directory. Fix the owner and mode, or point `audit.path` somewhere writable, then run the command from "Applying changes". |
| `doctor` fails on a backend or a model | The URL (ends in `/v1`; reachable from a container), the model id (the fix suggests up to five ids the server serves with the same prefix; the whole list is `curl <base_url>/models` from a host that can reach the server; the image has no curl) or `api_key_env` (the variable must be in `.env`; recreate the services). "json_schema request failed: … invalid_json_schema" means the server rejects the schema a run sends: set that model's `structured_output` to `json_object`. A `model <key> auditor schema` line failing with "json_schema request failed" under a passing `model <key>` line means the server accepts the gate's small schema but not the auditor's larger one (one required property per rule): set that model's `structured_output` to `json_object`. "the AuditByRule reply was cut …" is the same as the GateVerdict case (an AuditByRule needs about 60 tokens per rule plus any reasoning): raise `max_output_tokens`, or, when the message says the server's default output limit cut it, set `max_output_tokens` above that default. A request that timed out or overflowed the context is not a schema problem: follow the fix the line prints. The auditor line is absent under `--no-probe` and after a failed test completion. "the GateVerdict reply was cut at max_tokens=N" means the `max_output_tokens` you set for that model cut the reply (a GateVerdict needs about 150 tokens plus any reasoning the model emits first): raise it or unset it. A `json_object` model that answers with JSON that is not a GateVerdict should be set to `structured_output: none`, or replaced by a model that follows a JSON schema. A line that says "works after one repair turn" is a warning, not a failure: the model's first reply was not the requested JSON and its repaired one was; runs work, with a second request on such calls. "did not return the requested JSON …, even after one repair turn" means the repaired reply was wrong too: follow that line's fix. |
| `doctor`'s `model <key> context window` line fails: "did not see the start marker …" | The server's real window is smaller than that model's `context_window`, and it cuts a longer prompt without an error, so runs would read only part of the sources. Raise the server's window to the configured one (Ollama `OLLAMA_CONTEXT_LENGTH` or a Modelfile's `PARAMETER num_ctx`, llama.cpp `-c`, vLLM `--max-model-len`) or lower `context_window` to the server's (section 5, "Model servers", context windows), then run doctor again. "overflowed the server's context" is the same mismatch on a server that refuses instead. A warning "the reply lacks … though the server counted … about all of it" is a model that did not copy the markers back, or a server that counts the prompt before it cuts it: check both. "server reports M" under a larger configured window: lower `context_window` to M or raise the server's. "window not checked" is a warning: follow its fix and run doctor again. |
| A report lists "prompt cut by the model server: <model> …" (the review screen: "The model server cut the prompts sent to <model>") | That model's server read only part of two or more long prompts without an error: its real context length is well below the model's `context_window`. Raise the server's window to the configured one (Ollama `OLLAMA_CONTEXT_LENGTH` or a Modelfile's `PARAMETER num_ctx`, llama.cpp `-c`, vLLM `--max-model-len`) or lower `context_window` to the server's (section 5, "Model servers", context windows), run `corelata doctor`, then run the report again. The line needs a window roughly 3.5 times too small; a window about 2 times too small is caught only by doctor's `model <key> context window` line. On sources mostly in Cyrillic, Arabic or CJK script the line can appear on a server that cut nothing: a passing doctor `context window` line settles it. |
| `run ./install.sh first` | `.env` is missing, so there is no database password. Run `./install.sh`, or on an upgrade copy the old `.env`. |
| Port 8080 is taken | Set `CORELATA_HTTP_PORT=8081` (or another) in `.env` and recreate `api` (on Podman: `./install.sh --units-only`, then restart `corelata-api`). `CORELATA_HTTP_BIND=127.0.0.1` in the same file publishes the port on the loopback address only (behind a reverse proxy or an SSH tunnel). |
| Permission errors on `config/` | The containers run as uid 10001. Run `./install.sh` again: it makes the YAML files in `config/` and the packs readable, and names what it left closed. Open a file that is not secret with `chmod a+r`, and a prompts directory or a second packs directory with `chmod -R a+rX <directory>`. Never open a TLS client key: give it to uid 10001 (section 5, "TLS: your own CA and client certificates"). |
| `install.sh` says the bundle is damaged | A file differs from `SHA256SUMS`. Copy the bundle again and check it with `sha256sum -c corelata-<version>-linux-amd64.tar.sha256`. |
| `password authentication failed` in `docker compose logs migrate` | After an upgrade, `.env` was not copied, so `install.sh` wrote a new random password while the existing `corelata_pgdata` volume still holds the old one. Copy the old directory's `.env` into the new one, then run the command from "Applying changes". Do not use `down -v`: it deletes the data. |
| A run stays `created` | The worker is down: `docker compose ps worker`, then `docker compose logs worker`. |
| A run ended `failed` with "no queued job exists" | The queue was unavailable when the run was created; the worker's sweep closed it. Start the run again. |
| The review says "The revised report couldn't be written: …" (or was stopped, or stopped at the value check) | The run a return created ended without a report, often because the model server was unreachable. Fix the cause the message names (`docker compose logs worker`), then use **Return with note…** again (the previous note is offered) or **Accept**. |
| A return is refused with "was accepted; start a new run to change it" | The report was accepted, which is final. Start a new run on the same sources and statement; the accepted report stays as it was. |
| The project page says "Discovery did not start within … and was stopped" | No worker started the discovery within `worker.discovery_start_deadline_s` (default 60 minutes). Either the worker was stopped (`docker compose ps worker`, `docker compose logs worker`), or the worker was busy with runs: discoveries share `worker.concurrency` with runs and are picked first, but wait while every slot holds a run. Start a new discovery; raise `worker.concurrency` or `worker.discovery_start_deadline_s` if long runs keep the worker busy (section 5). |
| The project page says "Discovery did not finish within … and was stopped" | The worker started the discovery, but it did not finish within `worker.discovery_deadline_s` (default 10 minutes): a slow model server took too long, or the worker died while running it (`docker compose logs worker`). Start a new discovery; raise `worker.discovery_deadline_s` for a slow server (section 5). |
| The project page says "Discovery has not finished after 10 minutes" | The server did not end the discovery by its limit. One possible cause is a database clock that differs from the API's (a separate database host); check both hosts' clocks. Reload the page to read it again, or start a new discovery. |
| A report says "Stopping after the current step…" and does not move | Its worker died while running it, or the step is just long; cancelling again is harmless. A cancel ends the run at once when its worker's heartbeat is older than `worker.stalled_after_s` or its worker row was deleted: the screen then offers **Stop now…**, or run `docker compose exec api corelata cancel <run-id>` again. The run also ends on its own once a running worker requeues its job after `worker.stalled_after_s`; a second `corelata cancel` then answers that the run is already cancelled (section 7). |
| `migrate` or `doctor` says `base_url: … must not contain a query string` | Write the server's address and path only (`http://models:8000/v1`) and put a key in the variable `api_key_env` names (section 5). An unquoted `?` inside the shipped `{ base_url: …, … }` form is reported as invalid YAML at the `?` instead; the remedy is the same: remove the query. |
| A run failed with "model server unreachable (…)" | The model server named in the parentheses refused the connection, is not listening, or its name does not resolve from the containers. Check it is up and reachable from a container (`docker compose exec api corelata doctor`: it probes `/models` and prints `backend <name>` as FAIL with `unreachable:` and the error). To have runs wait for a server that is being restarted instead of failing, set `retry.outage_wait_s` (section 15). A certificate Corelata does not trust is not this error: it reads "certificate not trusted" (below). |
| A run, `doctor` or the API log says "certificate not trusted: set tls.ca_file …" (older versions: `ConnectError` with `CERTIFICATE_VERIFY_FAILED`) | The server's certificate was signed by a CA Corelata does not trust, usually your site's own. Put the CA's PEM file in `config/` and set `tls.ca_file` (every server) or `backends.<name>.ca_file` (that server only), then apply the change (section 5, "TLS: your own CA and client certificates"). "the server's certificate does not match the host" means the certificate names another host: put a name it names in `base_url`. "the server refused the connection for want of a client certificate it accepts" means the server asks for a client certificate (mutual TLS) and got none, or one its CA did not sign: set `client_cert` and `client_key`. A configuration error such as "tls.ca_file: cannot read …" or "holds no PEM certificate" names a file the containers cannot read or use: check that it is in `config/`, PEM, and readable by uid 10001: `chmod a+r` for a CA or a certificate, the owner for a key (section 5). |
| `restore.sh` stops with "could not list the database's schemas" | Read the lines under `psql said:` (a refused connection, a database that does not accept connections); start the database (`docker compose up -d --wait postgres`) or fix what psql names, then run the restore again. |
| A report is `findings_open` and lists "Stages incomplete at delivery" (the review's banner says "Delivered without a full check" and names the step) | The auditor or the conveyor could not produce valid output after its repair turn and one retry, so the report was delivered without it. "audit incomplete" means the rules were not checked on the delivered draft (any findings listed are the previous audit's, plus the engine's own unsourced-claim checks on the delivered draft); "conveyance skipped" means the writer's draft was delivered unedited. The writing page shows the failed step and its error. Usually the model is too small for that role: give the role a stronger model, or set `structured_output: json_schema` if the server supports it, then return the report for a rerun. |
| `doctor` or a run cannot reach a model server on the host (`host.docker.internal`) | The server listens on 127.0.0.1 only (Ollama's default), which a container cannot reach, or the host firewall blocks the Docker subnet. Make the server listen on 0.0.0.0 or on the Docker bridge address (for Ollama, `OLLAMA_HOST=0.0.0.0`), or allow the Docker subnet through the firewall. |
| An upload is refused with "needs OCR (needs_ocr)" | The PDF has scanned pages (pictures with no text layer), or the file is a picture (`.png`, `.jpg`, `.jpeg`). Set `ingest.ocr: auto` (section 5, "Scanned PDFs"). If it already is, the message says Tesseract is missing or names the language it could not load: run `corelata doctor` and follow its `ocr` line. |
| A profile is refused as a draft | It has `draft: true`. Review it and remove the flag. |
| `export error: PDF export failed: the PDF's fonts (Latin, Greek, Cyrillic and common symbols) have no glyph for U+…` | The report has characters the PDF's fonts cannot draw (section 7, "The PDF"). Download the Word, HTML or Markdown file instead; nothing else about the run is affected. |
| `export error: PDF export failed: the PDF export needs WeasyPrint and the Pango libraries …` or `… HarfBuzz's font subsetter …` | The image is not the one the bundle shipped, or was rebuilt without the Pango and HarfBuzz packages `deploy/docker/app.Dockerfile` installs. Load the bundle's image again. |
| The web app shows "could not be reached" | The API is down or restarting: `docker compose ps api`, `docker compose logs api`. Behind a proxy, check the proxy too. |
| 401 "missing X-Remote-User" | `auth.mode` is `trusted_header` and the request did not come through the proxy, or the header name differs. |
| A user cannot see a project (it is missing from their list, or its address answers 404 `project <id> not found`) | With `auth.groups_header` set, the project is restricted to groups the user is not in, or the proxy did not send their groups. Run `corelata project-groups "<project>"` to see the project's groups; open `/api/system/info` signed in as the user to see the groups Corelata received (`project_groups.groups`); names must match exactly, case included, and `auth.groups_delimiter` must be what the proxy puts between them. `corelata audit --user <user> --project "<project>"` shows the refusals as `not_found` (with `audit.sink: file`; otherwise `docker compose logs api`). Section 6, "Project groups", has the full checklist. |
| A report says the process writing it stopped responding | Its worker died. Any running worker re-queues it within about a minute of `worker.stalled_after_s`; if the message stays, no worker is running: `docker compose ps worker`. **Stop now…** or `corelata cancel <run-id>` ends it at once. |
| `systemctl --user` or `install.sh` says "Failed to connect to bus" (Podman) | A rootless install needs the service user's own systemd, which `sudo -u` and `su` do not start. Log in as that user directly (ssh or the console), with lingering on (`sudo loginctl enable-linger <user>`); `XDG_RUNTIME_DIR` must be `/run/user/<uid>`. |
| `doctor` cannot reach a model server on the host (`host.containers.internal`, Podman) | `host.docker.internal` does not resolve on Podman before 5.3: use `host.containers.internal`. The server must listen on an address the containers reach (0.0.0.0, not 127.0.0.1 only), and firewalld must let the traffic in (for example `sudo firewall-cmd --add-port=11434/tcp --permanent` and `sudo firewall-cmd --reload` for Ollama's port). |
| A value in `.env` keeps its quotes (Podman) | Podman's `--env-file` reads `KEY="value"` as the value `"value"`, quotes included. Remove the quotes, then run `./install.sh --units-only` and restart the services. |
| `corelata-migrate` failed with "the database did not accept connections within 300 s" (Podman) | The database was slow to start, often at boot on a busy host. Start it again: `systemctl --user restart corelata-migrate corelata-api corelata-worker`. |
| `install.sh`, `backup.sh` or `restore.sh` says "this install runs as ..." (Podman) | `.podman-scope` names the user the install runs as, or `system` for root, and the run came from someone else: often `sudo` on a rootless install. Run it as that user, logged in directly (not with `sudo -u` or `su`), or as root for `system`. |
| `corelata-api` or `corelata-worker` did not start (Podman) | They need `corelata-migrate` to succeed: `journalctl --user -u corelata-migrate` names the problem; fix it and run `systemctl --user restart corelata-migrate corelata-api corelata-worker`. |
| `./install.sh --units-only` says ".env is missing" | It never creates a password, since the database already has one. Run `./install.sh` for a new install, or copy the old directory's `.env` on an upgrade, then run it again. |
| Clicking a claim does not highlight it in the report, or the report shows without its layout; the console shows "Refused to execute inline script" or "Refused to apply inline style" | A proxy `Content-Security-Policy` whose `script-src` or `style-src` lacks `'unsafe-inline'`, or lists a nonce or hash, reaches the report frame. Start from the sample policy in section 6, "Content-Security-Policy": the end-to-end tests run behind it. |

## 12. Uninstall

```sh
docker compose down -v
docker image rm corelata/app:<version> postgres:16-alpine
```

`down -v` deletes the volumes: **all data is gone**, so take a backup first if you may want it.
Then remove the bundle directory. To stop the stack and keep the data, use `docker compose down`
without `-v`. If you ran the demo, remove it too:
`docker compose -f compose.yaml -f compose.demo.yaml down -v` (the project `corelata-demo`).

On Podman, as the service user: stop the services, remove the units and the data, then the
images and the bundle directory, with its `.engine` and `.podman-scope` (as root, the units are in
`/etc/containers/systemd/`):

```sh
systemctl --user stop corelata-api corelata-worker corelata-migrate corelata-postgres
rm ~/.config/containers/systemd/corelata*
systemctl --user daemon-reload
podman volume rm corelata_pgdata corelata_files
podman network rm corelata
podman image rm corelata/app:<version> postgres:16-alpine
```

## 13. What is inside

- **The app image** (`corelata/app:<version>`) holds the API with the built web app, the worker,
  the `corelata` command-line tool and the synthetic model server of the demo. It runs as uid:gid
  10001:10001, with the configuration read-only at `/etc/corelata`, the files volume at
  `/data/files`, the web app at `/opt/corelata/web` and the example sources at
  `/opt/corelata/examples`. The same image runs `migrate`, `worker` and `api`; only the command
  differs. It also carries Tesseract and the language packs it was built with, for scanned PDFs
  (section 5, "Scanned PDFs"), and WeasyPrint with Pango, HarfBuzz's font subsetter and the Noto
  fonts for the PDF export (section 7, "The PDF"; the symbol and math subsets are 0.14 MB of
  them): about 57 MB more than the image before it.
- **The database image** is the official `postgres:16-alpine`, unchanged.
- **`sbom/`** holds a software bill of materials in CycloneDX JSON for the app image
  (`app.cdx.json`), the database image (`postgres.cdx.json`) and the web app's dependencies
  (`web.cdx.json`).
- **`wheels/`** holds the wheel of `bonham-keel`, the open-source Python package Corelata shares
  with Bonham Technologies' other offline products, exactly as it is installed in the app image.
  It is there so you can verify and record what the image contains: `install.sh` never installs
  from it, and nothing at your site downloads it. Its SHA-256 is in `SHA256SUMS` and in
  `manifest.json`.
- **`manifest.json`** records the bundle's `version`, the source `commit`, the `platform`, when it
  was built, the id and tag of each image, the digest the database image was pulled by
  (`postgres_image`), the `packs` it carries, and the `bonham-keel` wheel (`version`, `file`,
  `sha256`).
- **Versions.** `VERSION`, the image's `org.opencontainers.image.version` label
  (`docker image inspect corelata/app:<version>`), `manifest.json`, `GET /api/health`, the foot of
  the web app's sidebar, Settings ▸ Technical details and `corelata --version` all carry the bundle's version. The Python package
  inside has its own version (`corelata --version` prints both when they differ).

### Hosts in FIPS mode

Corelata is not FIPS validated, and nothing here claims that it is. Its image is based on Debian,
has no FIPS provider, and does not switch to FIPS mode when the host is in it. What can be said:

- **What is tested.** The project's CI runs the engine's tests and one report on the image's own
  base and Python with OpenSSL's FIPS provider turned on as the system's default, so OpenSSL
  refuses algorithms such as MD5. The provider is built from OpenSSL's source for the test: it is
  not a validated module, and it is not in the image or the bundle.
- **What that covers.** Python's calls to the system's OpenSSL, such as the hashes of files and
  configurations. HTTPS to a model server uses the same OpenSSL, but the test's model server
  speaks plain HTTP, so HTTPS is not tested with the provider on.
- **MD5.** The PDF export still uses it to make each file's identifier, which protects nothing;
  the call is marked as not for security, which Python allows with the provider on.
- **What it does not cover.** Code that never asks the system's OpenSSL: Python's built-in digests
  (the overlap check uses BLAKE2), and the two Python packages that carry an OpenSSL of their own,
  `psycopg` (the database connection) and `cryptography` (reading encrypted PDFs). Postgres, the
  model servers and the reverse proxy are separate programs with their own cryptography. Neither
  a Red Hat host in FIPS mode nor the API's own tests are part of the test.
- **What fails with it on.** One thing is known: a PDF with the older encryption (RC4 or AES-128)
  that opens without a password, such as one whose author only turned off printing, needs MD5 to
  be read, so it is refused as "not a readable PDF file". Save it without encryption and upload it
  again. The shipped image, whose OpenSSL does not follow the host, still reads it.

`corelata doctor` prints a `fips` line: whether the host is in FIPS mode and, if it is, whether the
OpenSSL that Python uses follows it. On a host in FIPS mode the shipped image gives a warning, not
a failure: Corelata runs, with the image's own cryptography, which is not a validated module.
Whether that is acceptable is your security officer's decision.

## 14. Common questions

Short answers, each from the section it names.

**Does Corelata need internet access?** No, not at install and not at run time. The whole stack
runs on one Linux host under Docker or Podman, and the only servers it talks to are your own
OpenAI-compatible model servers (sections 1 and 2).

**Which model servers does it work with?** Anything that exposes an OpenAI-compatible `/v1` API:
vLLM, Ollama, TGI, a llama.cpp server or LM Studio, on the same host or elsewhere on your network
(section 2). Each role can use a different model ("Models and roles").

**Can I try it without a model server?** Yes. The demo uses a synthetic model that answers every
request with a placeholder, so its reports are structurally complete but say nothing true
(section 4).

**How do I check the files I carried in?** Check the checksums with `sha256sum -c`, and the
signed build provenance with `gh attestation verify`, before you carry the files in or, with the
saved attestation and trusted root, inside the air gap ("Verify the release", "Carry it across the
air gap").

**How do I know the configuration works?** Run `docker compose exec api corelata doctor`. It
checks the configuration, the database, the files volume, the standards pack and each model
server, and sends each model a small test completion; every check must pass or warn (section 3).

**Should the auditor be a different model from the writer?** When you have one, yes: a model
tends to favour its own drafts when it audits them, so give `roles.auditor` a second model,
preferably from a different family. `corelata doctor` warns when they are the same; runs work
either way ("Models and roles").

**Which files can be sources?** `.docx`, `.pdf`, `.txt`, `.md`, `.html`, `.json`, `.csv`,
`.xlsx`, `.pptx`, `.eml` and `.msg` files, `.vtt` and `.srt` transcripts, and `.png`, `.jpg` and
`.jpeg` pictures, read entirely on the host; any other file type is refused ("Source formats"). A scanned
PDF, a picture and the pictures on slides need `ingest.ocr: auto`, which reads them with
Tesseract inside the app image ("Scanned PDFs").

**Can a source steer the model?** Every prompt tells the model that source text is data, hidden
text is kept out of the models, and visible text that reads as an instruction to an AI is flagged
("Instructions in sources").

**What standard is a report held to?** The base pack's ICD 203 and ICD 206 rules. `config/packs/`
is yours to change, and a team profile adapts a pack without editing it ("Standards packs").

**What does a report export as?** DOCX, PDF (PDF/UA-1 and PDF/A-2a), HTML, Markdown and a JSON
trace (section 1).

**What happens to my data on an upgrade?** It stays in the two volumes (Docker's or Podman's). `migrate` upgrades
the database schema before the API and the worker start, and your packs are untouched. Take a
backup first: migrations only go forward (section 10).

**Who can use it?** With `auth: { mode: none }`, the default, anyone who can reach the port. For a
team, put a reverse proxy in front that signs people in and passes the user name in a header
(section 6).

## 15. When a model server goes down

A model server that is restarted, reloads a model or is short of memory refuses connections, times
out, or answers HTTP 429 or 5xx for a while. Corelata tries each request again, as the `retry`
section of `config/corelata.yaml` says. These are the defaults, used when the section is missing:

```yaml
retry:
  max_attempts: 4        # times one request is sent in all
  base_delay_s: 2        # the wait before the second time; it doubles for each one after
  max_delay_s: 60        # the longest of those waits
  # outage_wait_s: 900   # unset: give up after max_attempts
```

The waits start at `retry.base_delay_s` and double. Each is between half and the whole of its time,
at random, so parallel requests do not all come back at once.

**Without `retry.outage_wait_s`** a request to a server that refuses connections is given up after
about 7 to 14 seconds of waiting. A stage of a run tries once more, so a server that is away for
longer than about half a minute fails the run, and the run has to be started again. (A request
that times out takes its `timeout_s` each time, on top of the waits.)

**With `retry.outage_wait_s`** a run waits for the server instead. Set it to the longest restart
you want a run to survive, in seconds: 900 is a quarter of an hour.

- The time counts from when the server first failed the run, and is over when it answers again.
  While it stays down, a stage's second try, a request sent in parallel or the next stage does not
  start it over. When the time is up, one last request is sent; then the stage fails with the server's error and tries
  once more with `retry.max_attempts` requests, as without the setting, before the run fails.
- Waits go on growing up to `retry.max_delay_s`. A server that sends `Retry-After` with a 429 or
  503, in seconds or as a date, sets the next wait itself, up to the time that is left.
- `retry.max_attempts` still holds when the time is shorter than those attempts take, and for a
  streamed reply that ended before it was complete or took longer than `total_timeout_s`, since
  that server is there.
- An error that waiting cannot mend is not waited for, as without the setting: a refused key, an
  unknown model, a certificate Corelata does not trust.
- While a run waits, its page says "Waiting for the model server …" with the server's name under
  `backends` and since when, and `corelata status <run-id>` prints the same. The worker's log says
  when a wait starts and when the server is back.
- **Stop writing…** or `corelata cancel <run-id>` ends a wait within about a second, whether or
  not the backend streams.
- A waiting run keeps its place among the `worker.concurrency` jobs, so with every place taken by
  a waiting run, new runs stay queued until the server is back or the time is up.
- A ranker (`roles.ranker`) is not waited for: the run goes on with its built-in word ranking, as
  it does without the setting.
- A discovery waits too, but no longer than `worker.discovery_deadline_s` (default 600) lets it
  work. The commands that call the models themselves (`corelata run`, `check`, `profile`, `bench`)
  wait too; Ctrl+C stops them.
- The trace keeps every attempt with its error; past `retry.max_attempts`, without the request,
  which the earlier attempts show.

To rehearse it, run the synthetic model server with an outage and point a test configuration at it:
`corelata fake-openai --outage-s 60 --outage-after 3` answers three requests, drops every
connection for a minute and then answers again. `--outage-status 503 --outage-retry-after 10`
answers with that status and header instead of dropping the connection.
