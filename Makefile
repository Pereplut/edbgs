# Local development shortcuts. Not used by any deployment — the deployment is
# `docker compose up` and the runbooks in `docs/`.
#
# `seed` is the one target a requirement names: NFR-OPS-07, "`make seed`
# creates a synthetic squadron, systems, factions and several ticks for local
# development". The rest are here because a Makefile with a single target
# invites people to run the others by hand and get the flags wrong.

.POSIX:
.DEFAULT_GOAL := help

# Both compose files for local work: `docker-compose.yml` publishes no host
# ports for postgres or redis (NFR-OPS-05, domain rule 13), so the bindings
# the test suite and a local dev server connect to live only in the dev
# overlay. Never pass the overlay on a server.
COMPOSE_DEV := docker compose -f docker-compose.yml -f docker-compose.dev.yml
PYTHON ?= python

.PHONY: help
help:
	@echo "edbgs — local development targets"
	@echo
	@echo "  make services   start postgres and redis (dev overlay, host ports)"
	@echo "  make migrate    alembic upgrade head"
	@echo "  make seed       synthetic local dataset, from empty (NFR-OPS-07)"
	@echo "  make reseed     drop the data, migrate, seed again"
	@echo "  make loaddata   200 systems / 12 months of ticks (NFR-PERF-01)"
	@echo "  make loadtest   p95 page render under 20 concurrent users"
	@echo "  make test       pytest (needs services for the db tier)"
	@echo "  make check      ruff + mypy --strict + import smoke test"
	@echo "  make down       stop the services"
	@echo
	@echo "First run:  make services migrate seed"

.PHONY: services
services:
	$(COMPOSE_DEV) up -d postgres redis

.PHONY: down
down:
	$(COMPOSE_DEV) stop postgres redis

.PHONY: migrate
migrate:
	$(PYTHON) -m alembic upgrade head

# The acceptance criterion is "from empty, in one command", so this depends on
# `migrate`: a fresh clone's database has no schema, and a seed that failed
# with a missing-table error would not satisfy it.
.PHONY: seed
seed: migrate
	$(PYTHON) scripts/seed.py

# `seed` deliberately refuses a non-empty database — it writes an admin whose
# password is published in the script, and doing that to a real deployment by
# accident would be a security incident. This is the explicit "yes, this is my
# throwaway local database" path.
.PHONY: reseed
reseed: migrate
	$(PYTHON) scripts/seed.py --force

# NFR-PERF-01. Two steps on purpose: generating 286,525 observations takes a
# few minutes, and you measure many times against one dataset.
.PHONY: loaddata
loaddata: migrate
	$(PYTHON) scripts/seed.py --force --scale --systems 200 --months 12

.PHONY: loadtest
loadtest:
	$(PYTHON) scripts/loadtest.py

.PHONY: test
test:
	$(PYTHON) -m pytest

# Three gates, and the third is not redundant: neither `ruff` nor
# `mypy --strict` notices a circular import. One slipped past both in Phase 9
# while breaking every entry point, so `check_imports.py` imports each of them
# in its own interpreter. Comments live here rather than inside the recipe -
# a `#` line between recipe lines is accepted by GNU make and is not worth
# relying on.
.PHONY: check
check:
	$(PYTHON) -m ruff check .
	$(PYTHON) -m mypy --strict src tests scripts plugin
	$(PYTHON) scripts/check_imports.py
