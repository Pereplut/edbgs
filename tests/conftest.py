"""Shared pytest fixtures for the edbgs test suite.

Provides:
- explicit registration of the `db` marker for the services-required tier
  (real Postgres + Redis), so it can be deselected with `-m "not db"` when
  no services are running (Phase 0 acceptance, 06-PLAN.md).
- environment-based `Settings` override fixtures, isolated per test via
  `monkeypatch` and clearing the `get_settings()` cache.
- an async ASGI test client fixture (`httpx.ASGITransport`) with no live
  server and no bound port, for use by API-layer tests in this and later
  phases.

Implements test scaffolding for NFR-OPS-03 (`/healthz`, structured logging)
and NFR-OPS-05 (no application port reachable from outside the host).
"""

from __future__ import annotations

import os
import socket
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

# Phase 1 fixtures live in their own module to keep this file readable;
# importing them here is what makes them visible to every test. pytest's
# `prepend` import mode puts this directory on sys.path, so the module is
# importable by its bare name.
from identity_fixtures import (  # noqa: F401 - re-exported as fixtures
    client,
    db,
    migrated_database,
)
from ingest_fixtures import ingest_db  # noqa: F401 - re-exported as a fixture

REPO_ROOT = Path(__file__).resolve().parent.parent

# `scripts/` holds standalone tools with no package of their own — the
# external health check deliberately depends on nothing but the standard
# library (`NFR-OPS-06`, `AS-15`), so it is imported by path rather than
# installed. pytest only adds `tests/` on its own.
sys.path.insert(0, str(REPO_ROOT / "scripts"))

# The EDMC plugin is not part of the `edbgs` package — it is copied into
# EDMC's plugin folder and imports its own siblings by bare name, the way
# EDMC loads it. Putting its directory on the path is what lets the suite
# drive its batching, spooling and retry policy without EDMC installed
# (`plugin/README.md`, 06-PLAN.md Phase 8).
sys.path.insert(0, str(REPO_ROOT / "plugin" / "sich"))

# The command that brings up the `db` tier's services locally. Both compose
# files are required: `docker-compose.yml` publishes no host ports for
# `postgres` or `redis` (`NFR-OPS-05`, and domain rule 13 - only the proxy
# publishes), so the bindings this tier connects to exist only in the dev
# overlay. Naming the one-file form here would be worse than naming nothing:
# it brings both containers up healthy and every `db`-marked test goes on
# skipping, which looks like a broken suite rather than a missing port.
SERVICES_UP_COMMAND = (
    "docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d postgres redis"
)

# Connection strings for the "real services" tier. These match the
# credentials/ports the CI workflow's Postgres and Redis service containers
# publish (see .github/workflows/ci.yml) and are what a local
# `SERVICES_UP_COMMAND` (above) is expected to expose too.
# Overridable via EDBGS_TEST_DATABASE_URL / EDBGS_TEST_REDIS_URL for local
# runs against differently-configured services.
#
# Matches `edbgs.settings.Settings.database_url`'s default scheme and the
# `asyncpg` driver declared in pyproject.toml's main dependencies (SQLAlchemy
# resolves the dialect from the URL scheme, so this must stay in sync with
# whatever driver the app actually ships).
#
# 127.0.0.1, not "localhost": on a host that resolves "localhost" to ::1
# first, a client waits for the IPv6 attempt to time out before falling back
# to IPv4 — which on Windows with Docker Desktop costs about two seconds and
# makes `/healthz` (default timeout: 2 s) report a healthy database as down.
DEFAULT_TEST_DATABASE_URL = os.environ.get(
    "EDBGS_TEST_DATABASE_URL",
    "postgresql+asyncpg://edbgs:edbgs@127.0.0.1:5432/edbgs_test",
)
DEFAULT_TEST_REDIS_URL = os.environ.get("EDBGS_TEST_REDIS_URL", "redis://127.0.0.1:6379/0")

# A connection target that fails fast (connection refused, not a DNS or TCP
# timeout) so the "dependency is down" path can be exercised without any
# real infrastructure at all. Same `+asyncpg` scheme as above so the failure
# exercised is a genuine connection refusal, not an unrelated
# "driver/dialect not installed" error that would also happen to report
# `ok=False` and mask what's actually being tested.
UNREACHABLE_DATABASE_URL = "postgresql+asyncpg://edbgs:edbgs@127.0.0.1:1/edbgs"
UNREACHABLE_REDIS_URL = "redis://127.0.0.1:1/0"


def pytest_configure(config: pytest.Config) -> None:
    """Register markers, and turn application logging on.

    Logging is configured at INFO for the whole run because a log call is only
    *built* when its level is enabled: an `extra=` key that collides with a
    reserved `LogRecord` attribute raises `KeyError` at INFO and is silently
    fine at the default WARNING. Running the suite at WARNING therefore hides
    exactly the logging bugs that only ever appear in production, where
    `configure_logging` sets INFO.
    """
    from edbgs.logging import configure_logging

    configure_logging("INFO")

    config.addinivalue_line(
        "markers",
        "db: requires real Postgres and Redis reachable on localhost "
        f"(`{SERVICES_UP_COMMAND}`, or CI service containers). "
        'Deselect with `-m "not db"` when no services are running.',
    )


def _tcp_reachable(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


@pytest.fixture(scope="session")
def services_available() -> bool:
    """True if a real Postgres and Redis are reachable on the default test ports.

    Lets `db`-marked tests skip with a clear reason when run locally without
    `SERVICES_UP_COMMAND`, instead of erroring out with a raw connection
    traceback.
    """
    return _tcp_reachable("127.0.0.1", 5432) and _tcp_reachable("127.0.0.1", 6379)


def _clear_settings_cache() -> None:
    """Best-effort clear of the cached get_settings() so env overrides apply.

    A no-op (not a failure) if `edbgs.settings` cannot be imported yet.
    """
    try:
        from edbgs.settings import get_settings
    except ImportError:
        return
    cache_clear = getattr(get_settings, "cache_clear", None)
    if callable(cache_clear):
        cache_clear()


@pytest.fixture
def base_settings_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Common EDBGS_* env vars every test needs, independent of DB/Redis reachability."""
    monkeypatch.setenv("EDBGS_LOG_LEVEL", "INFO")
    monkeypatch.setenv("EDBGS_ENV", "test")
    monkeypatch.setenv("EDBGS_SECRET_KEY", "test-secret-key-not-used-anywhere-real")
    # The ASGI test client talks plain http://testserver, and a `Secure`
    # cookie would never be sent back — every session test would silently
    # exercise the anonymous path instead. Production keeps the default.
    monkeypatch.setenv("EDBGS_SESSION_COOKIE_SECURE", "false")
    _clear_settings_cache()


@pytest.fixture
def healthy_settings_env(base_settings_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point Settings at the real Postgres/Redis used by the `db` tier."""
    monkeypatch.setenv("EDBGS_DATABASE_URL", DEFAULT_TEST_DATABASE_URL)
    monkeypatch.setenv("EDBGS_REDIS_URL", DEFAULT_TEST_REDIS_URL)
    _clear_settings_cache()


@pytest.fixture
def degraded_settings_env(base_settings_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point Settings at connections that refuse immediately - both dependencies down."""
    monkeypatch.setenv("EDBGS_DATABASE_URL", UNREACHABLE_DATABASE_URL)
    monkeypatch.setenv("EDBGS_REDIS_URL", UNREACHABLE_REDIS_URL)
    _clear_settings_cache()


@pytest.fixture
def partial_degraded_settings_env(base_settings_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Real Redis reachable, database unreachable - exercises independent check reporting."""
    monkeypatch.setenv("EDBGS_DATABASE_URL", UNREACHABLE_DATABASE_URL)
    monkeypatch.setenv("EDBGS_REDIS_URL", DEFAULT_TEST_REDIS_URL)
    _clear_settings_cache()


async def _asgi_client() -> AsyncIterator[httpx.AsyncClient]:
    from edbgs.main import create_app

    app = create_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver", timeout=10.0
    ) as asgi_client:
        yield asgi_client


@pytest.fixture
async def app_client(healthy_settings_env: None) -> AsyncIterator[httpx.AsyncClient]:
    """Default async ASGI client - Settings pointed at the real services tier.

    Use this for tests that need a working app but don't care about
    DB/Redis reachability specifics.
    """
    async for asgi_client in _asgi_client():
        yield asgi_client


@pytest.fixture
async def app_client_healthy(healthy_settings_env: None) -> AsyncIterator[httpx.AsyncClient]:
    async for asgi_client in _asgi_client():
        yield asgi_client


@pytest.fixture
async def app_client_degraded(degraded_settings_env: None) -> AsyncIterator[httpx.AsyncClient]:
    async for asgi_client in _asgi_client():
        yield asgi_client


@pytest.fixture
async def app_client_partial_degraded(
    partial_degraded_settings_env: None,
) -> AsyncIterator[httpx.AsyncClient]:
    async for asgi_client in _asgi_client():
        yield asgi_client


@pytest.fixture
def repo_root() -> Path:
    return REPO_ROOT


@pytest.fixture
def test_database_url() -> str:
    """The DSN used by the `db`-tier fixtures/services, for tests (e.g. Alembic
    invocations) that need it as a plain string rather than via env vars.
    """
    return DEFAULT_TEST_DATABASE_URL


__all__ = [
    "REPO_ROOT",
    "DEFAULT_TEST_DATABASE_URL",
    "DEFAULT_TEST_REDIS_URL",
    "UNREACHABLE_DATABASE_URL",
    "UNREACHABLE_REDIS_URL",
]


def pytest_collection_modifyitems(config: pytest.Config, items: list[Any]) -> None:
    """Belt-and-braces: auto-skip `db`-marked tests when services aren't reachable.

    The marker itself (see pytest_configure above) is what lets a caller
    explicitly deselect the tier with `-m "not db"`. This hook additionally
    gives a clear skip reason for a plain `pytest` invocation with no
    Postgres/Redis running, instead of a wall of connection-refused
    tracebacks.
    """
    if _tcp_reachable("127.0.0.1", 5432) and _tcp_reachable("127.0.0.1", 6379):
        return
    skip_marker = pytest.mark.skip(
        reason="real Postgres/Redis not reachable on 127.0.0.1:5432 / 127.0.0.1:6379; "
        f"run `{SERVICES_UP_COMMAND}`, "
        'or deselect with -m "not db"'
    )
    for item in items:
        if "db" in item.keywords:
            item.add_marker(skip_marker)
