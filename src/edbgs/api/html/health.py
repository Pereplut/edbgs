"""Operational health endpoint.

Implements NFR-OPS-03 (partial): structured JSON health reporting for the
database, Redis and worker liveness. The full requirement also covers EDDN
connection age and last EDSM poll age; those fields are deferred until the
`eddn` subscriber and EDSM poller exist (Phase 4, per 06-PLAN.md) and are
recorded here as an explicit gap rather than silently dropped.

Each dependency check has its own timeout and returns a typed `CheckResult`
rather than raising, per CLAUDE.md's rule on external calls.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field

from fastapi import APIRouter, Response
from redis.asyncio import Redis
from sqlalchemy import text

from edbgs.eddn import status as eddn_status
from edbgs.models.session import get_engine
from edbgs.schemas.health import (
    CheckResult,
    EddnStatusView,
    EdsmStatusView,
    HealthResponse,
    WorkerStatus,
)
from edbgs.settings import get_settings
from edbgs.sources import status as edsm_status
from edbgs.worker.jobs import read_heartbeat_age_seconds

logger = logging.getLogger(__name__)

router = APIRouter()


async def _check_database(database_url: str, timeout_seconds: float) -> CheckResult:
    engine = get_engine(database_url)

    async def _ping() -> None:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))

    try:
        await asyncio.wait_for(_ping(), timeout=timeout_seconds)
    except TimeoutError:
        return CheckResult(ok=False, detail=f"timed out after {timeout_seconds}s")
    except Exception as exc:  # noqa: BLE001 - typed failure result, never propagate
        return CheckResult(ok=False, detail=str(exc))
    return CheckResult(ok=True, detail=None)


@dataclass(frozen=True, slots=True)
class _Subsystems:
    """Everything read from Redis in one visit."""

    worker_heartbeat_age: float | None = None
    eddn: EddnStatusView = field(default_factory=EddnStatusView)
    edsm: EdsmStatusView = field(default_factory=EdsmStatusView)


async def _check_redis(
    redis_url: str, timeout_seconds: float
) -> tuple[CheckResult, _Subsystems]:
    """Ping Redis and read every subsystem's status on the same connection.

    One connection for all of it: each status is only meaningful when Redis
    is reachable, and opening four clients to learn that would be four ways
    to fail where one will do.
    """
    client: Redis = Redis.from_url(redis_url, socket_timeout=timeout_seconds)
    try:
        await asyncio.wait_for(client.ping(), timeout=timeout_seconds)
        subsystems = await asyncio.wait_for(
            _read_subsystems(client), timeout=timeout_seconds
        )
    except TimeoutError:
        return (
            CheckResult(ok=False, detail=f"timed out after {timeout_seconds}s"),
            _Subsystems(),
        )
    except Exception as exc:  # noqa: BLE001 - typed failure result, never propagate
        return CheckResult(ok=False, detail=str(exc)), _Subsystems()
    else:
        return CheckResult(ok=True, detail=None), subsystems
    finally:
        await client.aclose()


async def _read_subsystems(client: Redis) -> _Subsystems:
    heartbeat = await read_heartbeat_age_seconds(client)
    eddn = await eddn_status.read_status(client)
    return _Subsystems(
        worker_heartbeat_age=heartbeat,
        eddn=EddnStatusView(
            connected=eddn.connected,
            last_message_age_seconds=eddn.last_message_age_seconds,
            counters=eddn.counters,
        ),
        edsm=EdsmStatusView(
            last_poll_age_seconds=await edsm_status.last_poll_age_seconds(client),
            last_poll_result=await edsm_status.last_poll_result(client),
        ),
    )


@router.get("/healthz", response_model=HealthResponse)
async def healthz(response: Response) -> HealthResponse:
    """Report database and Redis health.

    200 when every check passes, 503 when any check fails. `worker`, `eddn`
    and `edsm` are reported alongside the checks and do not score — see the
    module docstring for why a starting subsystem must not turn the endpoint
    red.

    Still deferred (NFR-OPS-03): queue depth and parse-failure rate, which
    belong with Phase 9's metrics.
    """
    settings = get_settings()

    database, (redis, subsystems) = await asyncio.gather(
        _check_database(settings.database_url, settings.healthcheck_timeout_seconds),
        _check_redis(settings.redis_url, settings.healthcheck_timeout_seconds),
    )

    checks = {"database": database, "redis": redis}
    all_ok = all(check.ok for check in checks.values())

    if not all_ok:
        logger.warning(
            "healthz.degraded",
            extra={"checks": {name: result.model_dump() for name, result in checks.items()}},
        )
        response.status_code = 503

    return HealthResponse(
        status="ok" if all_ok else "degraded",
        checks=checks,
        worker=WorkerStatus(last_heartbeat_age_seconds=subsystems.worker_heartbeat_age),
        eddn=subsystems.eddn,
        edsm=subsystems.edsm,
    )
