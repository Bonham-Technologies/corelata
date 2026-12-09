# CRL-3 follow-ups: the shared package bonham-keel

What has moved from Corelata into the shared package `bonham-keel`
(`Bonham-Technologies/bonham-keel`, import `bonham_keel`), the rulings made while moving it, and
what is left. The plan is `docs/superpowers/plans/2026-12-07-crl-3-shared-foundation-package.md`
(rulings `R-CRL3-<n>`). A module listed under **Moved** is changed in bonham-keel, never here: its
Corelata file is a re-export that keeps the old import path (R-CRL3-13). Every other module is
still a copy under spec §4.3, with its divergences in `docs/m<N>-followups.md`.

## The pin

`bonham-keel 0.0.2`, from C1. `engine/pyproject.toml` and `api/pyproject.toml` name the same
release wheel by URL (R-CRL3-6), and both `uv.lock` files record its SHA-256.

To move the pin: change the URL in both `pyproject.toml` files, run `uv lock` in `engine/` and
`api/` (restore `revision = 5` if uv rewrites it, then `uv lock --check`), and run the verify
command, `make deploy-check` and `make schema`. `engine/tests/test_keel.py`,
`api/tests/test_keel.py` and `deploy/tests/check_keel_wheel.py` fail when the two files or the
two locks disagree. Dependabot proposes no bump for a URL dependency, so a bump is always a C pull
request of the plan.

## Moved

| Corelata path | bonham-keel | Since | Notes |
| --- | --- | --- | --- |
| `engine/corelata/logs.py` | `bonham_keel.logs` | 0.0.2 (C1) | Corelata keeps `configure_json_logging(level, stream)` and its field list (`FIELDS`, which adds `discovery_id`); the handler, formatter and `remove_json_logging` are the shared objects. Code that builds `JsonFormatter` itself passes `FIELDS`: its default leaves out `discovery_id`. |
| `engine/corelata/text.py` (`clean_text`) | `bonham_keel.text` | 0.0.2 (C1) | `key_terms` stays in Corelata. |
| `engine/corelata/schema/common.py` | `bonham_keel.records` (`LLMCallRecord`, `Usage`) | 0.0.2 (C1) | The two reasoning fields (CRL-140) went into the shared record as a backport; `make schema` is unchanged. |
| `engine/corelata/schema/doctor.py` | `bonham_keel.records` (`CheckStatus`, `DoctorCheck`, `DoctorReport`) | 0.0.2 (C1) | |

`engine/corelata/product.py` builds Corelata's `Product` (R-CRL3-12) once; `test_keel.py`
holds it to the names Corelata already used (`CORELATA_`, `corelata.backends`,
`corelata.ingestors`, queue and logger `corelata`, `X-Corelata-`).

## Rulings

- **R-CRL3-C1-1 (0.0.2, not 0.0.1).** The `v0.0.1` tag has no release: its release workflow
  failed before publishing (setup-uv's `UV_PYTHON` pointed the wheel check at the wrong
  interpreter). bonham-keel 0.0.2 fixed it and is the first release, so C1 pins `v0.0.2`. The
  `v0.0.1` tag stays as it is (R-CRL3-5).
- **R-CRL3-C1-2 (PyPI as well).** bonham-keel's release workflow also uploads each release to
  PyPI with trusted publishing, which reserves the name with the real package. Corelata still
  pins the GitHub release wheel by URL and hash (R-CRL3-6), so no installer looks the name up on
  an index; the PyPI file is the same wheel, with the same SHA-256. Switching to a name pin is
  open question 1's (b), at `1.0.0`.
- **R-CRL3-C1-3 (extras).** The engine pins `bonham-keel[store,worker]` and the API
  `bonham-keel[api]`, as R-CRL3-6 shows, although 0.0.2 ships no module that needs them: their
  ranges equal the ones Corelata declares, so the lock resolves no new version, and later phases
  need no change to the requirement's shape. The engine keeps its own declarations of the same
  packages while its own code imports them.
- **R-CRL3-C1-4 (one reader of the locks).** `deploy/keel_wheel.py` is the one place that reads
  the wheel's URL and SHA-256 out of `api/uv.lock` and checks that `engine/uv.lock` agrees;
  `bundle.sh`, `check-bundle.sh` and `check-app-image.sh` call it.
- **R-CRL3-C1-5 (the hosted image).** `deploy/hosted/modal/app.py` now exports the lock with its
  hashes, installs it with `--require-hashes`, installs `engine/` and `api/` with `--no-deps`, and
  ends with a step that fails unless the installed bonham-keel is the version
  `engine/pyproject.toml` pins. The image is built only by the `hosted` deploy after merge, so
  that is where this step first runs.

## Later

- The next slices are the plan's phases 1 to 4 (`config` and the small `llm` modules, then the
  agent and the client, storage, the worker and API shells), each as an F, G and C pull request.
- Coglossa adopts 0.0.2 in its own G1 pull request; nothing here waits on it.
