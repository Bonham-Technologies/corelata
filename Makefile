.PHONY: test test-engine test-api test-web e2e dev-stack lint fmt schema db-up db-down image-app demo demo-down deploy-check site-check bundle airgap-test airgap-podman-test fips-test pdf-validate

CORELATA_VERSION ?= dev
# deploy/bundle.sh refuses any other platform: the bundle is linux/amd64 only
PLATFORM ?= linux/amd64

DB_URL ?= postgresql://corelata:corelata@127.0.0.1:55433/postgres
COMPOSE_DEV = docker compose -f deploy/compose.dev.yaml

test: test-engine test-api test-web

test-engine: db-up
	cd engine && CORELATA_TEST_DATABASE_URL=$${CORELATA_TEST_DATABASE_URL:-$(DB_URL)} uv run pytest

test-api: db-up
	cd api && CORELATA_TEST_DATABASE_URL=$${CORELATA_TEST_DATABASE_URL:-$(DB_URL)} uv run pytest

test-web:
	cd web && pnpm test

e2e: db-up
	cd web && pnpm build && CORELATA_TEST_DATABASE_URL=$${CORELATA_TEST_DATABASE_URL:-$(DB_URL)} pnpm e2e

dev-stack: db-up
	cd api && CORELATA_TEST_DATABASE_URL=$${CORELATA_TEST_DATABASE_URL:-$(DB_URL)} uv run python devstack.py --port 8080

db-up:
	$(COMPOSE_DEV) up -d --wait postgres

db-down:
	$(COMPOSE_DEV) down

lint:
	cd engine && uv run ruff check . && uv run ruff format --check .
	cd api && uv run ruff check . && uv run ruff format --check .
	cd web && pnpm lint

fmt:
	cd engine && uv run ruff format . && uv run ruff check --fix .
	cd api && uv run ruff format . && uv run ruff check --fix .
	cd web && pnpm fmt

schema:
	cd engine && uv run python -m corelata.schema.export ../schema
	cd api && uv run python -m corelata_api.openapi ../schema/openapi.json
	cd web && pnpm gen:api

# CRL-172: veraPDF validates a rendered PDF as PDF/A-2a and as PDF/UA-1, with no network. The
# image is pinned by digest (veraPDF 1.30.4; deploy/tests/check_workflows.py checks the pin).
VERAPDF_IMAGE := verapdf/cli@sha256:33c75662a7e35b4984b1debb67b6be92aaa7831137d3b78f555f67662f8e2733
PDF_FIXTURE_DIR := $(CURDIR)/.pdf-validate

pdf-validate:
	mkdir -p $(PDF_FIXTURE_DIR) && chmod 755 $(PDF_FIXTURE_DIR)
	cd engine && uv run python -m tests.render.write_fixture_pdf $(PDF_FIXTURE_DIR)/report.pdf
	@for flavour in 2a ua1; do \
	  result=$$(docker run --rm --network none -v "$(PDF_FIXTURE_DIR):/data:ro" $(VERAPDF_IMAGE) \
	    --flavour $$flavour --format text -v /data/report.pdf); \
	  echo "$$result"; \
	  echo "$$result" | grep -q "^PASS /data/report.pdf $$flavour" || exit 1; \
	done

# --provenance=false: buildx's attestation would make `docker save` a multi-manifest tar
image-app:
	docker build --provenance=false --platform $(PLATFORM) -f deploy/docker/app.Dockerfile \
	  --build-arg VERSION=$(CORELATA_VERSION) -t corelata/app:$(CORELATA_VERSION) .
	deploy/tests/check-app-image.sh corelata/app:$(CORELATA_VERSION)

COMPOSE_DEMO = cd deploy && CORELATA_DB_PASSWORD=$${CORELATA_DB_PASSWORD:-demo} \
  CORELATA_HTTP_BIND=127.0.0.1 docker compose -p corelata-demo -f compose.yaml -f compose.demo.yaml

# deploy/config/packs/ is git-ignored (an install's edited packs live there); a fresh clone gets
# the base pack, as install.sh does from the bundle, and an existing one is never overwritten.
demo: image-app
	@[ -d deploy/config/packs ] || { mkdir -p deploy/config/packs && \
	  cp -R engine/corelata/standards/packs/icd203-base deploy/config/packs/ && \
	  find deploy/config/packs -name __pycache__ -prune -exec rm -rf {} + ; }
	$(COMPOSE_DEMO) up -d --wait
	@echo "Corelata with the demo model: http://127.0.0.1:$${CORELATA_HTTP_PORT:-8080}"

demo-down:
	$(COMPOSE_DEMO) down -v

# Always the pinned shellcheck container, never a local binary or the runner's: a different
# shellcheck version has flagged what another accepts, so local runs and CI must agree.
SHELLCHECK := docker run --rm -v "$(CURDIR):/mnt" -w /mnt koalaman/shellcheck:v0.10.0

deploy-check:
	$(SHELLCHECK) deploy/*.sh deploy/tests/*.sh deploy/hosted/vercel/*.sh
	deploy/tests/test-install.sh
	deploy/tests/test-restore.sh
	deploy/tests/test-release-tag.sh
	python3 deploy/tests/check_compose.py
	python3 deploy/tests/check_workflows.py
	python3 deploy/tests/check_keel_wheel.py

# The public site's check (site/README.md); needs `cd web && pnpm install` for Playwright and axe.
# The docs generator's own tests run first (node:test, no dependencies).
site-check:
	node --test site/tools/build-docs.test.mjs site/tools/release-formats.test.mjs
	node site/check.mjs

bundle:
	deploy/bundle.sh
	deploy/tests/check-bundle.sh dist/$$(ls -t dist | grep -m1 'linux-amd64.tar$$')

airgap-test:
	deploy/tests/airgap-test.sh

# CRL-215: the same air-gap install under Podman with Quadlet units; needs Podman 4.9+, systemd
# and sudo. BUNDLE=<tar> reuses a bundle (the airgap CI job passes the one airgap-test built);
# without it the script builds one with Docker.
airgap-podman-test:
	deploy/tests/airgap-podman-test.sh $(if $(BUNDLE),--bundle "$(BUNDLE)")

# CRL-281: the engine's tests and one report with OpenSSL's FIPS provider on, on the app image's
# base; needs Docker and the network (about 25 minutes).
fips-test:
	deploy/tests/fips-test.sh
