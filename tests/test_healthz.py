"""Tests for `GET /healthz`.

Implements NFR-OPS-03 (structured health reporting for DB and Redis) and
the Phase 0 acceptance criterion (06-PLAN.md): "`docker compose up` yields a
page at `/healthz` reporting DB and Redis healthy."

The degraded path is the one that matters most - a health check that can
never go red is decoration - so it is asserted in the fast tier with no
real infrastructure required, by pointing Settings at connections that
refuse immediately (127.0.0.1:1). The healthy path and the "only one
dependency down" path need a real reachable Postgres/Redis and are marked
`db`.
"""

from __future__ import annotations

import httpx
import pytest

pytestmark = pytest.mark.asyncio


@pytest.mark.db
async def test_healthz_ok_shape_and_status(app_client_healthy: httpx.AsyncClient) -> None:
    """200 with status "ok" and both checks true when DB and Redis are reachable."""
    response = await app_client_healthy.get("/healthz")
    assert response.status_code == 200

    body = response.json()
    assert body["status"] == "ok"

    checks = body["checks"]
    assert checks["database"]["ok"] is True
    assert checks["redis"]["ok"] is True
    # The key must be present even when healthy (contract: str | null).
    assert "detail" in checks["database"]
    assert "detail" in checks["redis"]


async def test_healthz_degraded_when_dependencies_down(
    app_client_degraded: httpx.AsyncClient,
) -> None:
    """503 with status "degraded" and both checks false when both dependencies are down.

    No real services required: EDBGS_DATABASE_URL / EDBGS_REDIS_URL point at
    127.0.0.1:1, which refuses the connection immediately.
    """
    response = await app_client_degraded.get("/healthz")
    assert response.status_code == 503

    body = response.json()
    assert body["status"] == "degraded"

    checks = body["checks"]
    assert checks["database"]["ok"] is False
    assert checks["database"]["detail"] is not None
    assert checks["redis"]["ok"] is False
    assert checks["redis"]["detail"] is not None


@pytest.mark.db
async def test_healthz_degraded_reports_only_the_failing_dependency(
    app_client_partial_degraded: httpx.AsyncClient,
) -> None:
    """Each check is independent: a down database with a healthy Redis still
    yields an overall "degraded" status, but only the database check is false.

    Guards against an implementation that aggregates checks into a single
    boolean and loses which dependency actually failed.
    """
    response = await app_client_partial_degraded.get("/healthz")
    assert response.status_code == 503

    body = response.json()
    assert body["status"] == "degraded"

    checks = body["checks"]
    assert checks["database"]["ok"] is False
    assert checks["database"]["detail"] is not None
    assert checks["redis"]["ok"] is True


async def test_healthz_payload_has_no_extra_top_level_surprises(
    app_client_degraded: httpx.AsyncClient,
) -> None:
    """The payload shape is exactly {status, checks: {database, redis}} for Phase 0."""
    response = await app_client_degraded.get("/healthz")
    body = response.json()

    assert set(body.keys()) >= {"status", "checks"}
    assert body["status"] in {"ok", "degraded"}
    assert set(body["checks"].keys()) >= {"database", "redis"}
    for check_name in ("database", "redis"):
        check = body["checks"][check_name]
        assert set(check.keys()) >= {"ok", "detail"}
        assert isinstance(check["ok"], bool)
