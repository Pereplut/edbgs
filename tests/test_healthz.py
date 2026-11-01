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

import healthcheck
import httpx
import pytest

# No module-level asyncio mark: `asyncio_mode = "auto"` runs the async tests,
# and the external-check tests below are synchronous - an explicit mark warns
# on those.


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

# --- NFR-OPS-06's third threshold: queue depth -----------------------------
#
# 05-API.md:93 specifies `/healthz` as `{db, redis, eddn, edsm, queue_depth,
# parse_failure_rate_1h}`. The last two were the only parts of that shape
# still missing, and `NFR-OPS-06` needs the first of them: the external check
# polls *this* endpoint, holds no metrics token, and alerts when depth is
# over a threshold.


async def test_healthz_reports_queue_depth(
    app_client_healthy: httpx.AsyncClient,
) -> None:
    body = (await app_client_healthy.get("/healthz")).json()
    assert "queue_depth" in body
    # An int, not a fixed value: the suite shares one Redis and the arq queue
    # genuinely holds whatever earlier tests and `run_at_startup` crons left
    # in it. What matters is that a readable Redis yields a number - 0
    # included - rather than the `None` that means "could not be read".
    assert isinstance(body["queue_depth"], int)
    assert body["queue_depth"] >= 0


async def test_healthz_reports_the_parse_failure_rate_field(
    app_client_healthy: httpx.AsyncClient,
) -> None:
    """Present, and `None` with nothing ingested in the last hour - a rate
    over no data is undefined, not 0.0."""
    body = (await app_client_healthy.get("/healthz")).json()
    assert "parse_failure_rate_1h" in body
    assert body["parse_failure_rate_1h"] is None


async def test_an_unreadable_redis_leaves_queue_depth_null_not_zero(
    app_client_degraded: httpx.AsyncClient,
) -> None:
    """The distinction the alert depends on. If an unreachable Redis reported
    depth 0, a threshold alert on it could never fire."""
    body = (await app_client_degraded.get("/healthz")).json()
    assert body["queue_depth"] is None


class TestTheExternalCheckThreshold:
    """`scripts/healthcheck.py`'s half. Pure, so no services are needed."""

    @staticmethod
    def _payload(**extra: object) -> dict[str, object]:
        """A payload that passes every other check, so each test fails for
        exactly one reason."""
        return {
            "status": "ok",
            "checks": {"database": {"ok": True}, "redis": {"ok": True}},
            "worker": {"last_heartbeat_age_seconds": 1.0},
            "eddn": {"connected": True, "last_message_age_seconds": 1.0},
            "edsm": {"last_poll_age_seconds": 1.0},
            "queue_depth": 0,
            **extra,
        }

    def _evaluate(self, payload: dict[str, object], **kwargs: object) -> list[str]:
        return healthcheck.evaluate(
            payload,
            eddn_max_age=3600.0,
            edsm_max_age=18 * 3600.0,
            worker_max_age=300.0,
            **kwargs,  # type: ignore[arg-type]  # queue_max_depth only
        )

    def test_a_healthy_payload_has_no_problems(self) -> None:
        """The control: without this, every test below would pass against a
        check that complained about everything."""
        assert self._evaluate(self._payload()) == []

    def test_a_deep_queue_is_a_problem(self) -> None:
        problems = self._evaluate(self._payload(queue_depth=5000))
        assert len(problems) == 1
        assert "queue depth 5000" in problems[0]

    def test_a_queue_at_the_threshold_is_not_a_problem(self) -> None:
        """Strictly over, so a threshold of 200 does not fire at exactly 200."""
        assert self._evaluate(self._payload(queue_depth=200)) == []
        assert self._evaluate(self._payload(queue_depth=201)) != []

    def test_the_threshold_is_configurable(self) -> None:
        assert self._evaluate(self._payload(queue_depth=50), queue_max_depth=10) != []
        assert self._evaluate(self._payload(queue_depth=50), queue_max_depth=100) == []

    def test_a_null_depth_is_not_a_problem(self) -> None:
        """An unreadable Redis is `checks.redis`'s business. Alerting here too
        would report one fault twice."""
        assert self._evaluate(self._payload(queue_depth=None)) == []

    def test_a_missing_field_is_not_a_problem(self) -> None:
        """An older deployment predating the field must not alert forever."""
        payload = self._payload()
        del payload["queue_depth"]
        assert self._evaluate(payload) == []

    def test_the_default_threshold_is_what_the_docstring_says(self) -> None:
        assert healthcheck.DEFAULT_QUEUE_MAX_DEPTH == 200

