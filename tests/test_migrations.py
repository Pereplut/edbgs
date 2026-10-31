"""Alembic migration round-trip test.

Implements the Phase 0 acceptance criterion (06-PLAN.md): "one migration
applies and rolls back cleanly."

The test restores the schema when it is done. It shares one database with
the whole `db` tier, and `downgrade base` drops every table, so leaving the
database empty breaks whichever tests happen to be scheduled after it — a
failure that moves around as tests are added and reads as a bug in the
wrong file.

The test restores the schema when it is done. It shares one database with
the whole `db` tier, and `downgrade base` drops every table, so leaving the
database empty breaks whichever tests happen to be scheduled after it —
a failure that moves around as tests are added and reads as a bug in the
wrong file.

`alembic.ini` and `migrations/` did not exist at the time this test was
written (the app skeleton was being built concurrently). This test invokes
the standard `alembic upgrade head` / `alembic downgrade base` CLI against
`EDBGS_DATABASE_URL`, which is how Alembic is driven regardless of the
specific `env.py` wiring the implementation ends up with, rather than
importing any project-specific migration helper that may not exist yet.

Requires a real Postgres (schema uses partitions and Postgres-specific
types per CLAUDE.md) - marked `db`.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.db


def _run_alembic(*args: str, database_url: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["EDBGS_DATABASE_URL"] = database_url
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_migration_upgrade_head_then_downgrade_base_round_trips(
    services_available: bool,
    test_database_url: str,
) -> None:
    if not services_available:
        # `services_available` wants Redis up as well as Postgres, so the
        # reason names both: a missing Redis skips this migration test too,
        # and a message naming only Postgres sends you looking at the wrong
        # container.
        from conftest import SERVICES_UP_COMMAND

        pytest.skip(
            "real Postgres/Redis not reachable on 127.0.0.1:5432 / 127.0.0.1:6379; "
            f"run `{SERVICES_UP_COMMAND}`"
        )

    assert (REPO_ROOT / "alembic.ini").exists(), (
        "alembic.ini not found at repo root - migration scaffolding "
        "(owned by the app-skeleton work) has not been created yet"
    )
    assert (REPO_ROOT / "migrations").is_dir(), (
        "migrations/ directory not found at repo root - no revisions to test yet"
    )

    upgrade = _run_alembic("upgrade", "head", database_url=test_database_url)
    assert upgrade.returncode == 0, (
        f"`alembic upgrade head` failed (exit {upgrade.returncode}):\n"
        f"STDOUT:\n{upgrade.stdout}\nSTDERR:\n{upgrade.stderr}"
    )

    downgrade = _run_alembic("downgrade", "base", database_url=test_database_url)
    assert downgrade.returncode == 0, (
        f"`alembic downgrade base` failed (exit {downgrade.returncode}):\n"
        f"STDOUT:\n{downgrade.stdout}\nSTDERR:\n{downgrade.stderr}"
    )

    # Put the schema back. This test shares one database with every other
    # `db`-marked test, and `downgrade base` drops every table — so leaving
    # it there makes whichever tests happen to run afterwards fail with
    # "relation does not exist", in an order-dependent way that looks like a
    # bug in them rather than here.
    restore = _run_alembic("upgrade", "head", database_url=test_database_url)
    assert restore.returncode == 0, (
        f"could not restore the schema after the round trip "
        f"(exit {restore.returncode}):\n"
        f"STDOUT:\n{restore.stdout}\nSTDERR:\n{restore.stderr}"
    )
