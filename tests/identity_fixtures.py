"""Fixtures and helpers for the Phase 1 identity tests.

The `db` tier runs against a real Postgres, because the schema uses
identity columns, enums, JSONB, `inet`, array columns and a trigger — none of
which SQLite would exercise, and one of which (the append-only trigger on
`audit_log`) is the point of a test.

The helpers here drive the application the way a browser does: fetch a page,
read the CSRF token out of the rendered form, post it back. That means a
route that forgets to render the token, or a form whose action no longer
exists, fails a test rather than passing one built on hand-made requests.
"""

from __future__ import annotations

import re
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.auth.passwords import hash_password
from edbgs.models.identity import User
from edbgs.models.session import get_engine, get_redis, get_sessionmaker

REPO_ROOT = Path(__file__).resolve().parent.parent

# Order matters only for readability; CASCADE handles the dependencies.
PHASE_1_TABLES = (
    "audit_log",
    "api_token",
    "invitation",
    "membership",
    "squadron_faction",
    "squadron",
    "user_cmdr",
    "cmdr",
    "faction",
    '"user"',
)

CSRF_PATTERN = re.compile(r'name="csrf_token"\s+value="([^"]+)"')

TEST_PASSWORD = "correct horse battery staple"


def csrf_from(html: str) -> str:
    """Pull the CSRF token out of a rendered page, as a browser's form would."""
    match = CSRF_PATTERN.search(html)
    assert match is not None, "no CSRF token rendered on the page"
    return match.group(1)


def copyable_from(html: str) -> str:
    """Pull the one-shot value (invitation link, API token) out of a flash."""
    match = re.search(r'<code class="copyable">([^<]+)</code>', html)
    assert match is not None, "no copyable value rendered in the flash message"
    return match.group(1)


@pytest.fixture(scope="session")
def migrated_database(services_available: bool) -> str:
    """Apply the migration chain once per test session.

    Reads the DSN from the module-level constant rather than the
    `test_database_url` fixture, which is function-scoped: a session-scoped
    fixture cannot depend on it, and duplicating the constant would let the
    two drift.
    """
    if not services_available:
        pytest.skip("real Postgres not reachable on 127.0.0.1:5432")

    from conftest import DEFAULT_TEST_DATABASE_URL

    test_database_url = DEFAULT_TEST_DATABASE_URL
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=REPO_ROOT,
        env={**_alembic_env(test_database_url)},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, (
        f"alembic upgrade head failed:\n{result.stdout}\n{result.stderr}"
    )
    return test_database_url


def _alembic_env(database_url: str) -> dict[str, str]:
    import os

    env = os.environ.copy()
    env["EDBGS_DATABASE_URL"] = database_url
    return env


@pytest.fixture
async def db(
    migrated_database: str, healthy_settings_env: None
) -> AsyncIterator[AsyncSession]:
    """A clean database and a session on it, one per test.

    Truncation rather than a transaction-per-test: the application commits
    through its own sessions, so a test that wraps everything in one
    transaction would not see what the app wrote.

    The engine caches are cleared at both ends. `get_engine` is cached by
    URL for the life of the process, which is right for a server and wrong
    for a test suite: pytest-asyncio gives each test its own event loop, and
    an asyncpg connection made on a closed loop fails with "Event loop is
    closed" rather than anything that names the cause.

    Because the cleanup is a TRUNCATE of a shared database rather than a
    per-test transaction, **two `db`-marked test runs cannot share one
    database**. Run one suite at a time (or point the second at its own
    `EDBGS_TEST_DATABASE_URL`). Concurrent runs truncate each other's rows
    mid-test and surface as unique-violation and empty-page failures
    scattered across unrelated files, which reads like flakiness and is not.
    """
    _reset_engine_cache()

    engine = get_engine(migrated_database)
    async with engine.begin() as conn:
        # TRUNCATE, not DELETE: `audit_log` refuses DELETE by trigger
        # (FR-AUTH-09), which is exactly the behaviour under test elsewhere.
        await conn.execute(
            text(f"TRUNCATE {', '.join(PHASE_1_TABLES)} RESTART IDENTITY CASCADE")
        )

    factory = get_sessionmaker(migrated_database)
    try:
        async with factory() as session:
            yield session
    finally:
        await engine.dispose()
        _reset_engine_cache()


def _reset_engine_cache() -> None:
    get_engine.cache_clear()
    get_sessionmaker.cache_clear()
    # `get_redis` is cached by URL for the same reason and has the same
    # problem in a test suite: pytest-asyncio gives each test its own event
    # loop, and a connection made on a closed one fails with "Event loop is
    # closed" rather than anything that names the cause. Cleared at both ends
    # alongside the engine (`NFR-OPS-07`'s middleware reads Redis on every
    # request, so every `client` test touches this).
    get_redis.cache_clear()


@pytest.fixture
async def client(db: AsyncSession) -> AsyncIterator[httpx.AsyncClient]:
    """An ASGI client sharing the `db` fixture's database, with a cookie jar.

    The EDSM dependency is overridden with a canned transport for every test.
    Without this a route that resolves a system name reaches the real
    edsm.net: slow, flaky, rude to a volunteer-run service, and quietly
    passing when it should not. A test that wants a *specific* EDSM response
    overrides it again with its own stub.
    """
    from edbgs.auth.dependencies import edsm_client
    from edbgs.main import create_app
    from edbgs.sources.edsm import EdsmClient
    from edsm_fixtures import stub_transport

    app = create_app()
    app.dependency_overrides[edsm_client] = lambda: EdsmClient(
        transport=stub_transport()
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver", timeout=10.0
    ) as http_client:
        # Handed to the test so it can narrow the override further.
        http_client.app = app  # type: ignore[attr-defined]  # test-only handle
        yield http_client


async def make_user(
    session: AsyncSession,
    email: str,
    *,
    display_name: str = "Test User",
    is_global_admin: bool = False,
    acknowledged_privacy_notice: bool = True,
    password: str = TEST_PASSWORD,
) -> User:
    """Insert a usable account directly, for tests that are not about signup."""
    from edbgs.auth.service import now

    user = User(
        email=email,
        display_name=display_name,
        password_hash=hash_password(password),
        is_global_admin=is_global_admin,
        privacy_notice_version="test" if acknowledged_privacy_notice else None,
        privacy_notice_accepted_at=now() if acknowledged_privacy_notice else None,
    )
    session.add(user)
    await session.commit()
    await session.refresh(user)
    return user


async def sign_in(
    http_client: httpx.AsyncClient, email: str, password: str = TEST_PASSWORD
) -> None:
    """Sign in through the real form, leaving the session cookie in the jar."""
    form = await http_client.get("/login")
    assert form.status_code == 200

    response = await http_client.post(
        "/login",
        data={
            "email": email,
            "password": password,
            "csrf_token": csrf_from(form.text),
            "next": "/",
        },
    )
    assert response.status_code == 303, response.text
    assert response.headers["location"] == "/"


async def sign_out(http_client: httpx.AsyncClient) -> None:
    page = await http_client.get("/")
    await http_client.post("/logout", data={"csrf_token": csrf_from(page.text)})
    http_client.cookies.clear()


async def post_form(
    http_client: httpx.AsyncClient, url: str, page_url: str, **fields: str
) -> httpx.Response:
    """Post `fields` to `url`, taking the CSRF token from `page_url`'s form."""
    page = await http_client.get(page_url)
    assert page.status_code == 200, f"{page_url} -> {page.status_code}"
    return await http_client.post(
        url, data={**fields, "csrf_token": csrf_from(page.text)}
    )
