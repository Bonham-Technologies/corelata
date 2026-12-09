# CRL-3 Shared Package Plan (bonham-keel)

Ticket: CRL-3. Class: owner-merge (a contract both products depend on); every pull request in
this plan waits for the owner's merge.

**Goal:** Move the code Corelata copied from Coglossa (spec §4.3) into one shared Python package
in its own repository, in small slices, so a fix lands once instead of twice. Both products pin an
exact version; Corelata's air-gapped install gets it inside the offline bundle and never fetches
it.

**This pull request is the plan only.** No code moves, no dependency changes, and the spec is
not edited here (R-CRL3-2).

**Spec:** `docs/superpowers/specs/2026-10-12-corelata-v1-design.md` §4.3 (the copy rule and its
divergence log), §12 (the bundle), §13 (the gates), §15 (out of scope).

**Scope (owner, 2026-12-08).** bonham-keel is the shared base for Bonham's offline Python AI
products: Corelata, Coglossa, and any later product of that shape. It is not a base for every
Bonham repository: ESCAPESUITE, utah-neat and Bonham.Tech share no Python model code with them.
Unvarnish is left out for now. It is a command-line tool with no database, worker, API or web
app, and its model layer (the OpenAI and Anthropic SDKs, its own structured output, cache and
budget) was written on its own rather than copied, so there is nothing to extract. Whether it
adopts `bonham_keel.llm` once phase 2 ships is open question 5.

**Coglossa reference:** a read-only clone of `Bonham-Technologies/coglossa` at `ad33bbf`
(2026-12-06), compared with Corelata at `f2628ba`. Nothing was pushed or opened there.

## Non-goals

- No behaviour change in either product from the extraction itself. Where the two copies differ,
  the difference is settled in the shared package first, behind a default that keeps each
  product's current behaviour (R-CRL3-10).
- No shared web package, no shared `deploy/` and no shared ingestors in this plan (R-CRL3-7,
  R-CRL3-8, R-CRL3-9). They stay copied, and their divergence log stays open.
- No shared Alembic revisions: each product keeps its own migration chain (R-CRL3-11).
- No change to how a customer installs, upgrades, backs up or restores.

## Rulings

- **R-CRL3-1 (§15's out-of-scope line).** Spec §15 lists this extraction as out of scope for v1,
  "after both products are deployed". The owner approved doing it on 2026-10-28 and answered the
  two open choices on 2026-12-05 (new repository; wheel inside the offline bundle). That approval
  replaces the §15 line and the "only after both products are deployed" clause of the 2026-10-12
  row in §2.2. §4.3's copy rule stays in force for every module that has not moved yet. The §2.2
  row "Coglossa hook: … no shared code dependency at runtime" is untouched: it keeps Corelata from
  importing Coglossa, and the shared package package is neither product's code.
- **R-CRL3-2 (spec edits come with the code).** The first Corelata adoption pull request (C1)
  strikes the §15 line, adds a dated row to §2.2, adds to §4.3 "modules listed in
  `docs/crl-3-followups.md` come from the shared package", and adds the package to §4.1 and
  §12. Rulings made during execution and anything deferred go into `docs/crl-3-followups.md`.
- **R-CRL3-3 (repository).** `Bonham-Technologies/bonham-keel`, **public**, Apache-2.0 with the
  DCO sign-off check, as both products are. Public because a public product cannot build, and an
  outside contributor's pull request cannot run CI, against a private dependency, and because the
  bundle's SBOM names it anyway. The owner creates it (see "Owner steps").
- **R-CRL3-4 (names).** Python distribution `bonham-keel`, import name
  `bonham_keel`, one distribution with optional extras rather than several packages:
  `store` (SQLAlchemy, Alembic, psycopg), `worker` (procrastinate), `api` (FastAPI,
  python-multipart), `s3` (boto3), `testing` (pytest plugin). The core needs only pydantic,
  httpx, PyYAML and Jinja2. Dependency ranges are the ones both products already declare; they
  are identical today (pydantic `>=2.12,<3`, httpx `>=0.27,<1`, SQLAlchemy `>=2.0.36,<3`, Alembic
  `>=1.14,<2`, psycopg `>=3.2,<4`, procrastinate `>=3.12,<3.13`, FastAPI `>=0.115,<1`); both
  engine locks resolve pydantic 2.14.4 and both API locks 2.14.1.
  `testing.fake_openai`, `testing.fake_backend` and `testing.pdf` also run inside the app image
  (the demo's `fake-openai` service; `check-app-image.sh` reads a scanned page made with
  `testing.pdf`), so they need nothing beyond the core: the `testing` extra is only for the
  pytest plugin, which each product still loads through `pytest_plugins` in its `conftest.py`,
  never through a `pytest11` entry point that every pytest run would pick up. Corelata's scanned
  page (`Scan`, pypdfium2) and Coglossa's pictures (`testing/pictures.py`, Pillow) stay in the
  products and are passed in.
- **R-CRL3-5 (versions).** Semantic versioning, tags `v<version>` on the default branch. `0.x`
  while slices are still moving: a minor version may break, a patch version may not. `1.0.0` once
  both products have shipped a release built on it. A release is never deleted or re-tagged; a
  bad one is replaced by the next patch. A tag ruleset enforces it (owner step 2). The owner
  pushes each tag after merging the F pull request it releases (release publishing is
  owner-merge); the release workflow does the rest.
- **R-CRL3-6 (how a product pins it).** A PEP 508 direct reference to the release's wheel, in
  `engine/pyproject.toml`; both `engine/` and `api/` build with hatchling, which refuses a direct
  reference unless the project allows it:

  ```toml
  dependencies = [
    "bonham-keel[store,worker] @ https://github.com/Bonham-Technologies/bonham-keel/releases/download/v0.1.0/bonham_keel-0.1.0-py3-none-any.whl",
    ...
  ]

  [tool.hatch.metadata]
  allow-direct-references = true
  ```

  The URL is in the package's own metadata, not in `[tool.uv.sources]`, so every installer (uv,
  `uv --no-sources`, plain pip, a plugin author's environment) fetches the same file and none
  looks the name up on an index: a bare `bonham-keel==0.1.0` with the URL only in
  `[tool.uv.sources]` would resolve from PyPI wherever that table is ignored, and anyone could
  register the name there. The version is the one in the URL ("the pin" below). `uv.lock`
  records the wheel's SHA-256, so `uv sync --frozen` refuses a changed file; an install that
  bypasses the lock gets the right URL but no hash check, which is why C1 hashes the hosted
  image's install too. The API adds the `api` extra the same way. Each release is also uploaded
  to PyPI (open question 1), the same wheel with the same SHA-256, but no product install looks
  the name up there.
  Neither product is published to an index either, which would refuse a direct reference.
  **Air gap:** the wheel is downloaded only on the connected machine that builds the bundle
  (`make bundle` on a developer machine, or the `airgap` and `release` jobs, which build before
  they seal), never at install. It is downloaded there twice, and both copies are checked against
  the one SHA-256 in `api/uv.lock`, the lock the image is built from: by the image build's
  existing `uv sync --frozen` step (`deploy/docker/app.Dockerfile`), which installs it into
  `images/app.tar`; and by `bundle.sh`, which reads the URL and hash from `api/uv.lock`, refuses a
  mismatch, and writes the file under `wheels/` with a line in `SHA256SUMS` and a `bonham-keel`
  entry (version, file, sha256) in `manifest.json`. The image build keeps no copy of the wheel
  file, which is why `bundle.sh` fetches its own. `install.sh` never installs from `wheels/`:
  the package reaches the site inside `images/app.tar`, and `wheels/` is inventory, so the site
  can verify exactly what was installed. `install.sh` and the sealed half of `make airgap-test`
  touch no network, as today. `check-bundle.sh` fails when the wheel's hash differs from
  `api/uv.lock` or when `engine/uv.lock` records a different one; `check-app-image.sh` fails
  when the installed version differs from the pin. Considered and not chosen: committing the
  wheel into each product's repository (no new download host, but an unreviewable binary in git
  for every version).
- **R-CRL3-7 (web stays copied).** No npm package now. Measured: 38 files share a path between
  the two `web/src` trees (90 and 93 non-test files, the generated `api/schema.d.ts` left
  out); 2 are identical after renaming and 1,509 of Corelata's 3,570 lines in those files are
  common. The primitives have drifted in both directions (M4b, M18), and a second package
  manager's offline path would double the bundle work. Revisit after phase 5 (open question 3).
- **R-CRL3-8 (`deploy/` stays copied).** Spec §4.3 copied "all of `deploy/`", but shell scripts
  and Compose files are not a Python package. Measured: 17 files share a path outside
  `deploy/hosted/`; none is identical and 729 of Corelata's 1,563 lines are common (Coglossa
  carries a scorer image, a GPU overlay and language tiers). `deploy/hosted/` is closer (25
  files, 6 identical, 1,512 of 2,144 lines common) and is the first candidate if a shared deploy
  template is ever wanted. Out of this plan.
- **R-CRL3-9 (ingestors stay copied until the document model is shared).** Every ingestor
  returns the product's own `SourceDocument` and `Block`, and `schema/document.py` has 34 lines
  in common out of Corelata's 44 and Coglossa's 123 (formatting marks, keep reasons). Only
  `ingest/txt.py` is still identical. Moving them needs a shared document model first, which is
  a design of its own: phase 6 is a go/no-go, not a commitment.
- **R-CRL3-10 (which side wins).** "Coglossa leads; improvements may flow back." The shared
  module starts from Coglossa's current file. Each Corelata change logged as **backport** is
  added to it in the same bonham-keel pull request, with its test. Where the two conflict, the
  shared code takes Coglossa's shape and Corelata keeps its behaviour through a parameter whose
  default is Coglossa's. Coglossa-only behaviour that Corelata has never run (streamed answers,
  the repetition guard, pictures) arrives in Corelata **off**, and is turned on only by its own
  ticket with real-model numbers (the release gate in `CLAUDE.md`). The conflicts found:
  - `ChatRequest.extra_body` (Coglossa) against `ChatRequest.extra` (Corelata, CRL-140): the
    field is `extra_body`; Corelata's config key `request_extra` does not change.
  - `ChatResponse.reasoning`, `LLMCallRecord.reasoning` and `reasoning_chars`, `split_think`
    (Corelata, CRL-140): added to the shared types; absent values stay out of a dump, so
    Coglossa's traces read as before.
  - `OpenAICompatBackend`: Coglossa streams and guards against repetition loops (315 lines);
    Corelata sends strict JSON schemas and names an unreachable server (165 lines). The shared
    client has both; `stream` is a constructor argument Corelata passes as `False`.
  - `AgentRunner`: Corelata's `repair_messages`, `rejection_errors`, `request_messages` and
    `build_request` (M11, M15) are added; Coglossa's `run_plain` and `run_picture` stay.
  - `Storage`: Coglossa has `list_prefixes`, Corelata `list_keys`, streamed `put` and
    `storage_call` (M8, M19): the shared protocol has all four.
- **R-CRL3-11 (migrations).** The shared package owns helpers only: URL handling, `redact`,
  `error_reason`, the Alembic runner (`store/migrate.py`) and the `env.py` body (identical
  today). It ships **no revision**. Each product keeps its `versions/` directory, its revision
  ids and its procrastinate schema revisions, so no released database ever sees a new chain.
- **R-CRL3-12 (the product name is an argument).** A frozen `Product` value (name, display name,
  environment prefix, entry-point groups, queue name, logger name, header prefix) is built once
  by each product and passed in. The shared package reads no global and no environment variable
  of its own, and contains neither product's name.
- **R-CRL3-13 (plugin imports keep working).** Backends and ingestors are loaded from the
  entry-point groups `corelata.backends` and `corelata.ingestors`, and a plugin imports
  `corelata.llm.types`. Each moved module that a plugin can import stays as a one-line re-export
  under its old path, with a test that the old and new names are the same object. Removing a
  re-export is a breaking change with its own ticket.
- **R-CRL3-14 (gates in the new repository).** The same as the products': ruff (line length
  100), pytest with `filterwarnings = ["error"]` and a 95% branch-coverage gate, on Python 3.12
  and 3.13, once against the lowest declared dependency versions and once against the newest. An
  aggregate `ci-status` job is the one required check.
- **R-CRL3-15 (order inside a slice).** The bonham-keel release, then Coglossa adopts it (mostly its
  own code coming back, but the shared modules also carry Corelata's backports, such as the
  reasoning fields of `LLMCallRecord` and `ChatResponse` and the storage methods of R-CRL3-10,
  so Coglossa's generated schemas may change from G1 on), then Corelata adopts it (which is
  where Coglossa's later changes arrive). Slice 0 is the exception: Corelata goes first,
  because it carries the bundle work the owner's second answer asks for. The Coglossa pull
  requests are listed for order only; they follow that repository's own plan and review.
- **R-CRL3-16 (no changelog fragment here).** `changelog.d/` holds fragments for changes an
  operator or analyst can see; a plan changes nothing they can see. Each adoption pull request
  adds `changelog.d/CRL-3.md` lines only when an operator can see a difference (the bundle's
  `wheels/` directory in C1).

## What was measured

Each Coglossa file was renamed (`coglossa` → `corelata` in its three spellings) and diffed
against Corelata's. "Common" is the number of Coglossa's lines that survive in Corelata's file.

- **identical**: no difference after renaming.
- **parameterisable**: differs only in names, messages or a small hook; one file can serve both.
- **diverged**: behaviour differs on at least one side; needs R-CRL3-10 before it can move.
- **product-specific**: stays in the product.

The log column names the "Divergences from Coglossa" section that explains the difference
(`docs/m<N>-followups.md`). "Drift" means Coglossa changed after the copy, which no Corelata log
records: the spec's log only sees one direction. That is the main finding. At M1 the log says
"`llm/`: copied unchanged"; today 3 of the 60 same-path Python modules (47 in the engine, 13 in
the API, not counting `__init__.py`) are identical (`llm/retry.py`, `ingest/txt.py`,
`store/migrations/env.py`). Corelata's own changes made by tickets after M19 are not in a
"Divergences from Coglossa" section either; the table names the ticket where the history shows it
and says "not logged" otherwise.

### Engine (`engine/corelata/` against `engine/coglossa/`)

| Module | Corelata | Coglossa | Common | Status | Log | Target in `bonham_keel` | Phase |
| --- | ---: | ---: | ---: | --- | --- | --- | --- |
| `logs.py` | 47 | 47 | 45 | parameterisable (field list) | M3 | `logs` | 0 |
| `text.py` | 26 | 40 | 17 | `clean_text` shared; the rest product-specific | M1 | `text` | 0 |
| `schema/common.py` | 33 | in `schema/report.py` | - | diverged (Corelata's two reasoning fields; otherwise the same fields) | M1 backport, CRL-140 | `records` | 0 |
| `schema/doctor.py` | 27 | 27 | 26 | parameterisable | drift | `records` | 0 |
| `config.py` | 654 | 932 | 258 | scaffolding shared (15 same-named classes of 23 each side); sections product-specific | M1, M2, M17, M19 | `config` (base models, `ConfigError`, `ConfigIssue`, `config_hash`, `env_headers`) | 1 |
| `llm/retry.py` | 43 | 43 | 43 | identical | M1 | `llm.retry` | 1 |
| `llm/registry.py` | 43 | 44 | 42 | parameterisable (entry-point group) | M1 | `llm.registry` | 1 |
| `llm/payload.py` | 18 | 23 | 18 | parameterisable (Coglossa added `has_input`) | drift | `llm.payload` | 1 |
| `llm/types.py` | 67 | 72 | 63 | diverged, both sides | CRL-140, drift | `llm.types` | 1 |
| `llm/schema.py` | 50 | none | 0 | Corelata only; moves as a backport | M11 | `llm.schema` | 1 |
| `prompts/library.py` | 53 | 64 | 51 | parameterisable (Coglossa's language labels become a hook) | drift | `prompts.library` | 1 |
| `llm/agent.py` | 319 | 335 | 194 | diverged, both sides | M11, M15, drift | `llm.agent` | 2 |
| `llm/openai_compat.py` | 165 | 315 | 123 | diverged, both sides | M16, M17, CRL-140, drift | `llm.openai_compat` (+ Coglossa's `llm/loops.py`, 258) | 2 |
| `testing/fake_backend.py` | 41 | 63 | 35 | diverged (pictures, plain prompts); responder injected | M1, drift | `testing.fake_backend` | 2 |
| `testing/fake_openai.py` | 168 | 253 | 133 | diverged, both sides | M1, M15, drift | `testing.fake_openai` | 2 |
| `testing/pdf.py` | 110 | 87 | 66 | diverged | drift | `testing.pdf` | 2 |
| `testing/synthetic.py` | 453 | 176 | 61 | product-specific | M1 | stays | - |
| `storage.py` | 370 | 283 | 234 | diverged, both sides | M8, M19 | `storage` | 3 |
| `store/db.py` | 82 | 84 | 71 | diverged, small, both sides | drift | `store.db` | 3 |
| `store/migrate.py` | 84 | 73 | 68 | diverged, small | M3 backport | `store.migrate` | 3 |
| `store/migrations/env.py` | 28 | 28 | 28 | identical | - | `store.alembic_env` | 3 |
| `testing/pytest_db.py` | 61 | 58 | 38 | diverged | M3 backport | `testing.pytest_db` | 3 |
| `testing/postgres.py` | 134 | 72 | 38 | database helpers shared; `RunChannel` product-specific | M14 | `testing.postgres` | 3 |
| `testing/queue.py` | 30 | 27 | 25 | parameterisable | not logged | `testing.queue` | 3 |
| `store/models.py`, `versions/` | 365 | 304 | 141 | product-specific | M3 | stays (R-CRL3-11) | - |
| `worker/kick.py` | 89 | 86 | 80 | parameterisable (`priority`) | M19 | `worker.kick` | 4 |
| `worker/app.py` | 424 | 341 | 188 | shell shared (wiring, `queue_status`, `needs_worker`, requeue); tasks product-specific | M3, M4a, M8, M19 | `worker.shell` | 4 |
| `worker/execute.py` | 566 | 791 | 84 | product-specific | M3 | stays | - |
| `doctor.py` | 898 | 630 | 233 | diverged; mostly product checks | M3, M12, M13, M17, M19 | stays; revisit after phase 4 | - |
| `cli.py`, `cli_ops.py` | 1,584 | 726 | 262 | product-specific | M3 | stays | - |
| `ingest/txt.py` | 27 | 27 | 27 | identical | M1 | stays (R-CRL3-9) | 6? |
| `ingest/base.py` | 181 | 191 | 77 | diverged, both sides | CRL-176, CRL-177, drift | stays (R-CRL3-9) | 6? |
| `ingest/markdown.py` | 45 | 225 | 42 | diverged (Coglossa grew) | drift | stays | 6? |
| `ingest/docx.py` | 178 | 526 | 47 | diverged | drift | stays | 6? |
| `ingest/html.py` | 312 | 351 | 178 | diverged, both sides | not logged, drift | stays | 6? |
| `ingest/pdf.py` | 151 | 114 | 82 | diverged (OCR) | not logged, drift | stays | 6? |
| `ingest/registry.py` | 97 | 123 | 46 | diverged | M1 | stays | 6? |

### API (`api/corelata_api/` against `api/coglossa_api/`)

| Module | Corelata | Coglossa | Common | Status | Log | Target | Phase |
| --- | ---: | ---: | ---: | --- | --- | --- | --- |
| `openapi.py` | 36 | 39 | 33 | parameterisable | M4a | `api.openapi` | 4 |
| `proxy.py` | 52 | 32 | 22 | diverged (Corelata fails closed) | M19 backport | `api.proxy` | 4 |
| `web.py` (SPA mount) | 64 | 67 | 38 | diverged | M4a, M14 | `api.spa` | 4 |
| `headers.py` | 67 | 94 | 24 | diverged | M14 | `api.headers` | 4 |
| `errors.py` | 146 | 114 | 61 | handler scaffold shared; exception map product-specific | M4a | `api.errors` | 4 |
| `auth.py` | 29 | 81 | 18 | trusted-header user shared; Coglossa's groups and roles product-specific | M4a, M18 | `api.auth` | 4 |
| `uploads.py` (`read_upload`) | 109 | in `routes/projects.py` | - | diverged | M4a | `api.uploads` | 4 |
| `routes/progress.py` (SSE) | 65 | 67 | 37 | response helper shared; the feed product-specific | M9, M14 | `api.sse` | 4 |
| `app.py`, `main.py`, `context.py` | 297 | 211 | 148 | lifespan shape shared; contents product-specific | M4a, M16, M19 | stays; uses the helpers above | - |
| `routes/*` (other), `progress_feed.py`, `run_listener.py` | - | - | - | product-specific | M4a, M9, M14 | stays | - |

### Not Python

| Area | Same-path files | Identical | Common lines | Ruling |
| --- | ---: | ---: | --- | --- |
| `web/src` (non-test, without the generated `api/schema.d.ts`) | 38 | 2 | 1,509 of 3,570 | stays copied (R-CRL3-7) |
| `deploy/` without `hosted/` | 17 | 0 | 729 of 1,563 | stays copied (R-CRL3-8) |
| `deploy/hosted/` | 25 | 6 | 1,512 of 2,144 | stays copied (R-CRL3-8) |

Reproduce: clone Coglossa read-only, then for a pair of files
`diff <(sed -e 's/COGLOSSA/CORELATA/g' -e 's/Coglossa/Corelata/g' -e 's/coglossa/corelata/g' "$COGLOSSA/engine/coglossa/llm/types.py") engine/corelata/llm/types.py`.

## Phases

Every pull request below is owner-merge. "Verify" is the command whose success is the
acceptance test, beside the listed criteria. F is the new repository, C is Corelata, G is
Coglossa. A slice's three pull requests are opened in the order of R-CRL3-15, each only after the
one before it has merged; after an F pull request, that also means the owner has pushed its tag
and the release carries its assets (R-CRL3-5).

**Phase 0: prove the delivery path with the smallest code.**

- **F0: bootstrap, release `v0.0.1`.** `pyproject.toml` (hatchling, extras of R-CRL3-4), CI of
  R-CRL3-14, DCO check, `LICENSE`, `NOTICE`, `CONTRIBUTING.md`, `SECURITY.md`, Dependabot, a
  release workflow that on a `v*` tag builds the wheel and sdist, writes `SHA256SUMS`, attests
  build provenance and attaches all of it to the GitHub release. The workflow token stays
  read-only by default; the release job alone declares `contents: write`, `id-token: write` and
  `attestations: write` in its own YAML, so no repository setting is needed for it.
  Content: `Product` (R-CRL3-12), `logs`, `text.clean_text`, `records` (`LLMCallRecord`,
  `Usage`, the doctor records).
  Accept: the wheel installs into an empty Python 3.12 and 3.13 environment with only the core
  dependencies; `python -c "import bonham_keel"` imports no SQLAlchemy, FastAPI or boto3.
  Verify: `make lint && make test && make build`.
  After merge, the owner pushes `v0.0.1` (R-CRL3-5). C1 opens only once the `v0.0.1` release
  carries its wheel, `SHA256SUMS` and attestation. *As it went (2026-12-09):* the `v0.0.1`
  release workflow failed before publishing, so the tag has no release; bonham-keel 0.0.2 fixed
  the workflow, added the PyPI upload and is the first release. C1 and G1 pin `0.0.2`
  (Corelata's `docs/crl-3-followups.md`, R-CRL3-C1-1).
  Rollback: none needed; nothing depends on it yet.
- **C1: Corelata pins `0.0.1` and ships it in the bundle.** The direct reference and hatchling
  setting of R-CRL3-6 in `engine/` and `api/`; `logs.py`, `text.clean_text`, `schema/common.py`
  and `schema/doctor.py` become re-exports (R-CRL3-13); `bundle.sh` writes `wheels/` and the
  manifest entry; `check-bundle.sh`, `check-app-image.sh` and `test-install.sh` check them; the
  operator guide's bundle listing gains the directory and says that `install.sh` never installs
  from it; the spec edits of R-CRL3-2; `docs/crl-3-followups.md` starts. The hosted demo's
  image (`deploy/hosted/modal/app.py`) is a third install path: today it runs
  `uv export --frozen … --no-hashes` and `uv pip install --system -r /tmp/req.txt /src/engine
  /src/api`, which checks no hash and re-reads the engine's `pyproject.toml` outside the lock.
  C1 keeps the hashes in the export, installs it with `--require-hashes`, then installs the two
  local projects with `--no-deps`, and adds a last build step that fails unless the installed
  `bonham-keel` version equals the pin. `.github/workflows/hosted.yml` deploys that image
  after CI passes on `main`.
  Accept: `make schema` leaves `schema/` and `web/src/api/schema.d.ts` unchanged; the engine and
  API coverage gates hold, with the before and after percentages in the pull request; the
  `airgap` job passes; the bundle grows by less than 1 MB; `uv export --frozen --no-dev --extra
  s3 --no-emit-project` in `api/` lists the release URL with the lock's SHA-256; the
  `hosted-modal` job passes; after merge, the `hosted` workflow builds the Modal image with the
  pin, its version step passes, and its smoke test (`deploy/hosted/smoke.py`) passes. The image
  is built only by that deploy, so a failure there reverts C1.
  Verify: `make lint && make -o db-up test && make deploy-check && make airgap-test`, and the
  `hosted-modal` check of `deploy/hosted/README.md`.
  Rollback: revert the pull request (one squash commit restores the four files, the pin, the
  bundle scripts and the hosted image's install).
- **G1: Coglossa pins `0.0.1`** the same way, including its own bundle.
  Verify: Coglossa's verify command and its air-gap test. Rollback: revert.

**Phase 1: configuration scaffolding and the small LLM modules, `v0.1.0`.**

- **F1.** `config` (the base models both products share, strict pydantic, `ConfigError`,
  `ConfigIssue`, `config_hash`, `env_headers`, the loader taking a `Product`), `llm.types`,
  `llm.retry`, `llm.payload`, `llm.registry`, `llm.schema`, `prompts.library` with a
  render hook. Conflicts settled as R-CRL3-10 says, each with a test from the side that had it.
  Accept: both products' existing tests for these modules, ported, pass unchanged in meaning.
  Verify: `make lint && make test`.
- **G2, then C2: adopt `0.1.0`.** The product's `config.py` keeps its own sections and root
  model and subclasses the shared bases.
  Accept (C2): `config_hash` of every fixture config is byte-for-byte what it was (the existing
  pinned tests); a test loads a backend plugin through `corelata.backends` using only old import
  paths; `make schema` unchanged; coverage gates hold.
  Verify (C2): `make lint && make -o db-up test && make deploy-check`. Rollback: revert.

**Phase 2: the agent, the OpenAI-compatible client and the fakes, `v0.2.0`.**

- **F2.** `llm.agent`, `llm.openai_compat`, `llm.loops`, `testing.fake_backend`,
  `testing.fake_openai` (the synthetic responder is passed in), `testing.pdf`.
  Verify: `make lint && make test`.
- **G3, then C3: adopt `0.2.0`.**
  Accept (C3): with `stream=False` every request body the tests record is identical to today's
  (`corelata doctor` sends what a run sends); `corelata doctor` and
  `corelata bench --scenarios real` against an OpenAI-family provider and a local server, with
  the numbers posted on the ticket, before merge; coverage gates hold.
  Verify (C3): `make lint && make -o db-up test && make e2e`. Rollback: revert; no stored data
  changes shape.

**Phase 3: storage and the database helpers, `v0.3.0`.**

- **F3.** `storage` (local and S3, `storage_call`), `store.db`, `store.migrate`,
  `store.alembic_env`, `testing.pytest_db`, `testing.postgres`, `testing.queue`.
  Verify: `make lint && make test` against Postgres 16.
- **G4, then C4: adopt `0.3.0`.**
  Accept (C4): `corelata migrate` on a database at each released revision ends at the same head
  with no new revision; the app image still carries no `boto3`; backup and restore tests pass.
  Verify (C4): `make lint && make -o db-up test && make deploy-check && make airgap-test`.
  Rollback: revert; the database is untouched by this phase.

**Phase 4: the worker shell and the API shell, `v0.4.0`.**

- **F4.** `worker.kick`, `worker.shell`, `api.openapi`, `api.proxy`, `api.spa`, `api.headers`,
  `api.errors`, `api.auth`, `api.uploads`, `api.sse`.
  Verify: `make lint && make test`.
- **G5, then C5: adopt `0.4.0`.**
  Accept (C5): `schema/openapi.json` unchanged; the route list test
  (`test_every_screen_has_its_routes`) unchanged; the security headers and CSP tests unchanged;
  the `api.proxy` fail-closed tests unchanged; the hosted demo's smoke test passes after a
  deploy.
  Verify (C5): `make lint && make -o db-up test && make e2e && make deploy-check`.
  Rollback: revert.

**Phase 5: `1.0.0`.** After each product has shipped one release built on `0.4.x`, an F pull
request writes the compatibility promise into the shared package's README, and the owner tags
`v1.0.0` on it with no code change. Each product then closes the "Divergences from Coglossa"
bullets for moved modules in its follow-up files.

**Phase 6 (go/no-go): ingestors.** A short design for a shared document model, with the measured
cost of moving both products' ingestors onto it. Built only if the owner approves that design.

Sizes: F0 and C1 are the largest for process (new repository, bundle plumbing); F2 and C3 are
the largest for risk. F2 is also the largest move: Coglossa's six files come to about 1,310
non-test lines before Corelata's backports. `llm.openai_compat` imports `llm.loops`, so those two
cannot be split; if review asks, the three `testing` fakes move to a separate F2b.

## Risks

- **Coverage gates.** Moved modules are well tested, so taking them out of `corelata` can lower
  the product's percentage even though no test was lost. Each adoption pull request reports the
  figure before and after; when it would fall below 95%, the pull request adds tests for what
  remains. The gate is never lowered and no file is added to an omit list.
- **`filterwarnings = ["error"]`.** A warning raised inside the shared package fails both
  products' suites. The shared package runs the same setting, on both Python versions and both ends
  of its dependency ranges, and never adds a `DeprecationWarning` in a patch release.
- **Generated schemas.** `LLMCallRecord` and `Usage` appear in `schema/run-trace.schema.json`
  and others. Moving a class must not change its name, field order or description; "`make
  schema` unchanged" is an acceptance line of every Corelata phase.
- **Migrations.** Sharing a revision would give a deployed database a second history. R-CRL3-11
  keeps revisions out of the package, and C4 tests the upgrade from every released revision.
  Procrastinate's schema is a product migration too, so the `worker` extra keeps the products'
  range (`>=3.12,<3.13`); widening it is a minor release that each product adopts only together
  with its own procrastinate schema revision.
- **Air-gap bundle and offline build.** A pure-Python wheel adds well under 1 MB. The image
  build and `bundle.sh` gain one download host (the release asset) on the connected machine; a
  missing or changed asset fails the build at the lock's hash, never at the customer's site.
  The hosted demo's image is the one install outside `uv sync`; C1 gives it the same hash check.
  Mirroring the asset is open question 1's alternative.
- **No automatic bumps or advisories.** Dependabot proposes no bump for a URL-sourced
  dependency, and advisory databases match by name and index version, so neither will flag a
  bonham-keel release. bonham-keel bumps are manual, through the G and C pull requests; the
  shared package's own Dependabot and security sweep watch its dependencies.
- **Python versions.** CI and the image run 3.12; local development often runs 3.13. The
  shared package tests both and declares `>=3.12`. Corelata already uses 3.12-only syntax
  (`def capped[T]`), so nothing below 3.12 is in reach.
- **Release coupling.** A fix now takes two steps (bonham-keel release, then the pin). The exact
  pin means neither product moves until it chooses to, and neither product's CI runs in the
  shared package's. A product that needs an urgent fix may patch locally, log it in its follow-up
  file as a divergence, and remove the patch at the next pin.
- **Drift during the work.** Coglossa keeps changing while slices are in flight. Each F pull
  request names the Coglossa commit it started from; the matching G pull request must show no
  unexplained difference from that commit's files.
- **Plugin authors.** R-CRL3-13 keeps the old import paths. Without the re-exports this would be
  a breaking change to an integration API.
- **Two logs become three places.** Until phase 5, a module is either copied (log in
  `m<N>-followups.md`) or shared (change it in the shared package). `docs/crl-3-followups.md` lists
  which is which, so nobody edits a re-export.

## Owner steps

1. Create the repository `Bonham-Technologies/bonham-keel`: public, Apache-2.0, default branch
   `main`, squash merges only, delete head branches on merge. Grant the Claude GitHub App access
   to it. Done on 2026-12-08, still private and empty: make it public before C1, and give `main`
   a first commit (the `LICENSE` file) so F0's pull request has a base. Its fleet registry entry
   comes in a bonham-ops pull request.
2. Add a ruleset on `main`: pull request required, the status check `ci-status` required and
   strict (branch up to date), no force pushes, no deletions. Add a tag ruleset on `v*` that
   blocks deletion and update (or turn on immutable releases), so a release is never deleted or
   re-tagged (R-CRL3-5).
3. Install the DCO app on the repository, as on the two products.
4. Reserve the PyPI name `bonham-keel` before F0 opens: an empty placeholder release
   (`0.0.0`, a README pointing to the repository, no code). *Done differently:* the owner set up
   PyPI trusted publishing for `release.yml`, and the 0.0.2 release (2026-12-09) holds the name
   with the real package.
5. Enable Dependabot alerts and security updates, private vulnerability reporting, and secret
   scanning with push protection.
6. Answer open question 1 before F0 merges (questions 1 and 2 are answered); 3, 4 and 5 can wait
   for their phases.
7. Merge each pull request of the plan in order. After merging each F pull request, push its tag
   (`v0.0.1`, `v0.1.0`, `v0.2.0`, `v0.3.0`, `v0.4.0`, then `v1.0.0`) on the merge commit; the
   adoption pull requests open only once that release's assets exist. Before merging C3, read the
   real-model numbers on the ticket. After C1 merges, check that the hosted deploy and its smoke
   test passed.

## Open questions

1. **Publish to a package index as well?** (a) GitHub releases only, as planned: one download
   host at build time, and the direct reference of R-CRL3-6 means no installer asks an index for
   the name. Without the reservation of owner step 4, (a) still leaves the name open on PyPI for
   anyone to register, and anything that looks it up by name (a typed `pip install`, a scanner)
   would find theirs. (b) Also publish real releases to PyPI: the standard source, Dependabot
   can propose the bump, but it is a public promise before `1.0`, and the products would switch
   from the direct reference to a name pin with hashes. (c) Releases plus the wheel committed in
   each product: no download at build time, a binary in git. **Recommendation: (a) with the
   name reserved now, (b) at `1.0.0`.** **Answered by the owner, 2026-12-08:** releases go to
   PyPI as well; the owner set up trusted publishing and asked for the upload, which bonham-keel's
   release workflow does from 0.0.2 on. The products keep the direct reference of R-CRL3-6 until
   `1.0.0`, so nothing they install changes; switching to a name pin with hashes is (b)'s step,
   decided then.
2. **The names.** Answered by the owner on 2026-12-08: repository
   `Bonham-Technologies/bonham-keel` (created that day), distribution `bonham-keel`, import name
   `bonham_keel`. The plan first proposed `foundation` / `bonham-foundation`.
3. **A shared web package later?** (a) Leave the web copied for good. (b) After phase 5, plan an
   npm package for the primitives and the test harness, with its own offline path.
   **Recommendation: decide after phase 5, with a fresh measurement; nothing is lost by
   waiting.**
4. **Streamed answers in Corelata.** Phase 2 brings Coglossa's streaming client and repetition
   guard into reach, off. Turning them on is a product choice for the air-gapped customer's
   model servers: (a) stay off, (b) a ticket to bench and enable. **Recommendation: (b), after
   phase 2 merges.**
5. **Unvarnish and the model client.** After phase 2, the shared client has strict JSON schemas,
   streaming and the repetition guard. (a) Unvarnish keeps its own model layer. (b) A ticket to
   measure whether `bonham_keel.llm` can replace its OpenAI-compatible backend, keeping its
   Anthropic backend. **Recommendation: decide after phase 2 merges, with (b) only if the
   measurement shows less code and no lost behaviour.**
