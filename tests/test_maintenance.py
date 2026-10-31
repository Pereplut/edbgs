"""Read-only maintenance mode (`NFR-OPS-07`, `D-37`).

Covers Phase 9's bullet: "Maintenance mode serves a read-only notice while a
migration runs, and ingestion resumes from the plugin spool afterwards
without loss."

The second clause is the one with a sharp edge, and it is not really about
this module at all — it is about the status code. The plugin discards a batch
on any 4xx other than `429` and spools on `>= 500`, so a refusal sent with
`423 Locked` would throw away the data the bullet says must survive. The test
that matters most here therefore asserts the plugin's own classifier spools
on what the middleware actually returns, rather than asserting a number and
hoping the two agree.

The policy itself (`blocks`) is pure and tested without Redis or an app.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from time import monotonic

import httpx
import pytest
from client import Outcome, Response, classify
from redis.asyncio import Redis

from edbgs import maintenance
from edbgs.api.v1.app import API_PREFIX
from edbgs.models.session import get_redis
from edbgs.settings import get_settings

# No module-level mark: `TestThePolicy` is pure and must keep running when no
# services are up - the policy is the part most worth being able to check
# anywhere. `asyncio_mode = "auto"` handles the async tests, so marking them
# explicitly would only warn on the sync ones.


@pytest.fixture
async def redis_client(healthy_settings_env: None) -> AsyncIterator[Redis]:
    """A client of this test's own, built and closed inside its event loop.

    Deliberately *not* the cached `get_redis` client. These tests exercise the
    flag functions directly rather than going through the app, so they do not
    need to share its client - and they do not depend on the `db` fixture,
    which is what clears the cache between tests. Borrowing the cached client
    here means inheriting a connection made on an event loop pytest-asyncio
    has since closed, which fails with "Event loop is closed" and names
    nothing useful.
    """
    client: Redis = Redis.from_url(get_settings().redis_url)
    try:
        yield client
    finally:
        await client.aclose()


class TestThePolicy:
    """Pure. No services, no app."""

    @pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS"])
    def test_reads_pass(self, method: str) -> None:
        assert maintenance.blocks(method, "/systems/1") is False

    @pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
    def test_writes_are_blocked(self, method: str) -> None:
        assert maintenance.blocks(method, "/upload") is True

    def test_the_method_is_matched_case_insensitively(self) -> None:
        assert maintenance.blocks("get", "/systems/1") is False

    def test_healthz_is_never_blocked(self) -> None:
        """`NFR-OPS-06` polls it; alerting through planned work would train
        whoever is on call to ignore the alerts."""
        assert maintenance.blocks("POST", "/healthz") is False

    def test_static_is_never_blocked(self) -> None:
        """A notice that renders unstyled looks like the crash it replaces."""
        assert maintenance.blocks("GET", "/static/edbgs.css") is False

    def test_a_path_merely_starting_with_an_allowed_name_is_still_blocked(
        self,
    ) -> None:
        """`/healthzzz` is not `/healthz`. A bare `startswith` would exempt
        it, and an exemption is an unauthenticated write path."""
        assert maintenance.blocks("POST", "/healthzzz") is True
        assert maintenance.blocks("POST", "/staticky") is True

    def test_login_is_blocked(self) -> None:
        """Signing in mints a session, which is a write."""
        assert maintenance.blocks("POST", "/login") is True


@pytest.mark.db
class TestTheFlag:
    async def test_it_is_off_by_default(self, redis_client: Redis) -> None:
        await maintenance.disable(redis_client)
        assert await maintenance.is_enabled(redis_client) is False

    async def test_enable_then_disable(self, redis_client: Redis) -> None:
        await maintenance.enable(redis_client)
        assert await maintenance.is_enabled(redis_client) is True
        await maintenance.disable(redis_client)
        assert await maintenance.is_enabled(redis_client) is False

    async def test_both_are_idempotent(self, redis_client: Redis) -> None:
        await maintenance.enable(redis_client)
        await maintenance.enable(redis_client)
        assert await maintenance.is_enabled(redis_client) is True
        await maintenance.disable(redis_client)
        await maintenance.disable(redis_client)
        assert await maintenance.is_enabled(redis_client) is False

    async def test_the_static_override_wins_without_touching_redis(
        self, redis_client: Redis
    ) -> None:
        await maintenance.disable(redis_client)
        assert (
            await maintenance.is_enabled(redis_client, static_override=True) is True
        )

    async def test_an_unreachable_redis_fails_open(self) -> None:
        """The flag must not be able to trap the deployment closed: if Redis
        cannot be read, requests are served (`D-37`)."""
        unreachable: Redis = Redis.from_url(
            "redis://127.0.0.1:1/0", socket_connect_timeout=0.25, socket_timeout=0.25
        )
        try:
            assert await maintenance.is_enabled(unreachable) is False
        finally:
            await unreachable.aclose()


@pytest.mark.db
class TestTheFlagCache:
    """Bounding what the flag costs when Redis is slow or gone.

    This exists because of a measured failure, not a hypothetical one: with
    Redis unreachable, the first version of this middleware put ~2.3 s of DNS
    and connect timeout on *every* page render, turning a 25 ms page into a
    2.3 s one and serialising 20 concurrent users into 45 s at p95. Failing
    open was already correct; failing open quickly was the missing half.
    """

    async def test_an_unreachable_redis_fails_open_fast(self) -> None:
        """The regression test for the load-test finding. A connect timeout
        per request is what made the page unusable, so the bound matters as
        much as the answer."""
        maintenance.forget_cached_flag()
        unreachable = get_redis("redis://127.0.0.1:1/0")
        try:
            started = monotonic()
            assert await maintenance.is_enabled(unreachable) is False
            first = monotonic() - started

            started = monotonic()
            assert await maintenance.is_enabled(unreachable) is False
            second = monotonic() - started
        finally:
            await unreachable.aclose()
            get_redis.cache_clear()
            maintenance.forget_cached_flag()

        # The first probe is bounded by the client's own timeout...
        assert first < 2.0, f"first probe took {first:.2f}s"
        # ...and the second does not probe at all.
        assert second < 0.05, f"cached answer took {second:.3f}s"

    async def test_the_answer_is_reused_within_the_window(
        self, redis_client: Redis
    ) -> None:
        await maintenance.disable(redis_client)
        assert await maintenance.is_enabled(redis_client) is False

        # Set the key behind the cache's back - no `enable()`, so nothing
        # invalidates - and the stale answer must still be returned.
        await redis_client.set(maintenance.MAINTENANCE_KEY, "1")
        try:
            assert await maintenance.is_enabled(redis_client) is False
        finally:
            await redis_client.delete(maintenance.MAINTENANCE_KEY)
            maintenance.forget_cached_flag()

    async def test_toggling_through_enable_takes_effect_at_once(
        self, redis_client: Redis
    ) -> None:
        """`enable`/`disable` invalidate, so the CLI is not seen to do nothing
        for two seconds."""
        await maintenance.disable(redis_client)
        assert await maintenance.is_enabled(redis_client) is False
        await maintenance.enable(redis_client)
        try:
            assert await maintenance.is_enabled(redis_client) is True
        finally:
            await maintenance.disable(redis_client)


@pytest.mark.db
class TestTheRefusal:
    """Through the real app, with the real flag."""

    @staticmethod
    async def _close(client: httpx.AsyncClient) -> Redis:
        # `get_redis` is cached by URL, so this is the same client the
        # middleware reads - no app state involved.
        redis = get_redis(get_settings().redis_url)
        await maintenance.enable(redis)
        return redis

    async def test_a_read_is_still_served_and_carries_the_notice(
        self, client: httpx.AsyncClient
    ) -> None:
        """"Serves a read-only notice" — the page works and says so."""
        redis = await self._close(client)
        try:
            response = await client.get("/login")
            assert response.status_code == 200
            assert "Read-only maintenance" in response.text
        finally:
            await maintenance.disable(redis)

    async def test_a_write_is_refused_with_503_and_retry_after(
        self, client: httpx.AsyncClient
    ) -> None:
        redis = await self._close(client)
        try:
            response = await client.post("/login", data={"email": "x@y.test"})
            assert response.status_code == 503
            assert response.headers["retry-after"] == str(
                maintenance.RETRY_AFTER_SECONDS
            )
        finally:
            await maintenance.disable(redis)

    async def test_the_refusal_still_carries_the_security_headers(
        self, client: httpx.AsyncClient
    ) -> None:
        """The middleware order this depends on is easy to reverse by
        accident, and the result would be a response without the CSP."""
        redis = await self._close(client)
        try:
            response = await client.post("/login", data={"email": "x@y.test"})
            assert "Content-Security-Policy" in response.headers
            assert response.headers["X-Content-Type-Options"] == "nosniff"
        finally:
            await maintenance.disable(redis)

    async def test_healthz_keeps_answering(self, client: httpx.AsyncClient) -> None:
        redis = await self._close(client)
        try:
            response = await client.get("/healthz")
            assert response.status_code in (200, 503)
            # 503 here would be `/healthz`'s own verdict on a subsystem, not
            # the maintenance refusal, so the body must be its JSON report.
            assert "checks" in response.text or "status" in response.text
        finally:
            await maintenance.disable(redis)

    async def test_nothing_is_refused_when_the_flag_is_clear(
        self, client: httpx.AsyncClient
    ) -> None:
        """The control: these tests would all pass against a middleware that
        refused writes unconditionally."""
        response = await client.post("/login", data={"email": "x@y.test"})
        assert response.status_code != 503


@pytest.mark.db
class TestTheIngestSurface:
    async def test_ingest_is_refused_as_json_not_html(
        self, client: httpx.AsyncClient
    ) -> None:
        """The plugin reads an envelope, not a page."""
        redis = get_redis(get_settings().redis_url)
        await maintenance.enable(redis)
        try:
            response = await client.post(
                f"{API_PREFIX}/ingest/journal-lines", json={"lines": []}
            )
            assert response.status_code == 503
            body = response.json()
            assert body["error"]["code"] == "maintenance"
        finally:
            await maintenance.disable(redis)

    async def test_the_plugin_spools_the_refusal_rather_than_dropping_it(
        self, client: httpx.AsyncClient
    ) -> None:
        """The acceptance bullet's real content: "ingestion resumes from the
        plugin spool afterwards without loss".

        Asserted by handing the plugin's own classifier the server's actual
        reply, so the two cannot drift. A `423` here — the tidier status —
        would come back REFUSED and the batch would be discarded.
        """
        redis = get_redis(get_settings().redis_url)
        await maintenance.enable(redis)
        try:
            response = await client.post(
                f"{API_PREFIX}/ingest/journal-lines", json={"lines": []}
            )
            result = classify(
                Response(status=response.status_code, body=response.content)
            )
            assert result.outcome is Outcome.RETRY, (
                "the plugin would discard this batch — maintenance must answer "
                "with a status its classifier treats as retryable"
            )
        finally:
            await maintenance.disable(redis)
