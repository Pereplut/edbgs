"""The worker heartbeat and how `/healthz` reports it.

Implements the worker half of NFR-OPS-03 and supports NFR-OPS-06, whose
external check has to distinguish "the worker is alive" from "the queue is
quiet".

There is also a Phase 0 regression guarded here: `arq` refuses to start with
no function and no cron job registered, so an empty `WorkerSettings` makes
the `worker` container crash-loop while every other service comes up
healthy — visible only in `docker compose ps`.
"""

from __future__ import annotations

import httpx
import pytest
from redis.asyncio import Redis

from edbgs.worker.jobs import (
    HEARTBEAT_KEY,
    read_heartbeat_age_seconds,
    write_heartbeat,
)
from edbgs.worker.settings import WorkerSettings


class TestWorkerRegistration:
    def test_at_least_one_job_is_registered(self) -> None:
        """arq: "at least one function or cron_job must be registered"."""
        assert WorkerSettings.functions or WorkerSettings.cron_jobs

    def test_the_heartbeat_runs_at_startup(self) -> None:
        """So `/healthz` reports the worker as alive from the moment it boots."""
        heartbeat_jobs = [
            job for job in WorkerSettings.cron_jobs if job.name.endswith("heartbeat")
        ]
        assert len(heartbeat_jobs) == 1
        assert heartbeat_jobs[0].run_at_startup is True


@pytest.mark.db
@pytest.mark.asyncio
class TestHeartbeatRoundTrip:
    async def test_write_then_read_gives_a_small_age(self) -> None:
        from conftest import DEFAULT_TEST_REDIS_URL

        client: Redis = Redis.from_url(DEFAULT_TEST_REDIS_URL)
        try:
            await client.delete(HEARTBEAT_KEY)
            assert await read_heartbeat_age_seconds(client) is None

            await write_heartbeat(client)
            age = await read_heartbeat_age_seconds(client)
            assert age is not None
            assert 0 <= age < 5
        finally:
            await client.delete(HEARTBEAT_KEY)
            await client.aclose()

    async def test_a_corrupt_value_reads_as_no_heartbeat(self) -> None:
        """A junk key must not turn `/healthz` into a 500."""
        from conftest import DEFAULT_TEST_REDIS_URL

        client: Redis = Redis.from_url(DEFAULT_TEST_REDIS_URL)
        try:
            await client.set(HEARTBEAT_KEY, "not-a-timestamp")
            assert await read_heartbeat_age_seconds(client) is None
        finally:
            await client.delete(HEARTBEAT_KEY)
            await client.aclose()


@pytest.mark.db
@pytest.mark.asyncio
class TestHealthzReporting:
    async def test_healthz_reports_the_heartbeat_without_scoring_it(
        self, app_client_healthy: httpx.AsyncClient
    ) -> None:
        """A worker that has never beaten is reported, not marked degraded."""
        from conftest import DEFAULT_TEST_REDIS_URL

        client: Redis = Redis.from_url(DEFAULT_TEST_REDIS_URL)
        try:
            await client.delete(HEARTBEAT_KEY)
            response = await app_client_healthy.get("/healthz")
            assert response.status_code == 200
            body = response.json()
            assert body["status"] == "ok"
            assert body["worker"]["last_heartbeat_age_seconds"] is None

            await write_heartbeat(client)
            body = (await app_client_healthy.get("/healthz")).json()
            assert body["worker"]["last_heartbeat_age_seconds"] is not None
        finally:
            await client.delete(HEARTBEAT_KEY)
            await client.aclose()
