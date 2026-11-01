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
from hmac import compare_digest
from typing import Annotated

from fastapi import APIRouter, Header, Response
from fastapi.responses import PlainTextResponse
from redis.asyncio import Redis
from sqlalchemy import text

from edbgs import metrics as metrics_collector
from edbgs.auth.errors import not_found
from edbgs.eddn import status as eddn_status
from edbgs.ingest.parse_rate import read_parse_failure_rate
from edbgs.metrics import ARQ_QUEUE_KEY
from edbgs.models.session import get_engine, get_redis, session_scope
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
    queue_depth: int | None = None
    parse_failure_rate_1h: float | None = None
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
        # `NFR-OPS-06` alerts on this, so it is read here rather than left to
        # `/metrics`: the external check polls this endpoint and holds no
        # metrics token.
        queue_depth=int(await client.zcard(ARQ_QUEUE_KEY)),
        # Published by the worker every five minutes rather than computed
        # here: the figure behind it is a JSONB scan of `ingest_job`, and a
        # liveness endpoint that slows down as the deployment gets busier
        # has its failure mode backwards.
        parse_failure_rate_1h=await read_parse_failure_rate(client),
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

    Queue depth and the one-hour parse-failure rate complete 05-API.md's
    shape for this endpoint. They are here *as well as* in `/metrics`
    (`NFR-OPS-04`) and that is not duplication: `NFR-OPS-06` has the external
    check poll this endpoint, and that check holds no metrics token. Both are
    reported and neither is scored, exactly like the subsystem ages - the
    external check owns the thresholds (`D-24`).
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
        queue_depth=subsystems.queue_depth,
        parse_failure_rate_1h=subsystems.parse_failure_rate_1h,
    )


@router.get("/metrics", response_class=PlainTextResponse)
async def metrics(authorization: Annotated[str | None, Header()] = None) -> Response:
    """Prometheus exposition for `NFR-OPS-04`.

    **404, not 401, when no token is configured**, and 404 on a wrong one.
    The endpoint either exists for the scraper that holds the credential or
    does not exist at all; answering 401 would confirm to anyone asking that
    this deployment has metrics worth guessing at, which is a free hint for
    nothing gained. Same reasoning as the admin routes, which 404 for a
    non-admin.

    Unlike `/healthz` this is **not** anonymous. `/healthz` is deliberately
    open because the external check (`NFR-OPS-06`) polls it and reports only
    up/down; metrics carry volumes and queue depth, which describe how busy a
    squadron is.
    """
    settings = get_settings()
    expected = settings.metrics_token
    if not expected:
        raise not_found("Not found.")

    presented = ""
    if authorization and authorization.lower().startswith("bearer "):
        presented = authorization[len("bearer ") :].strip()
    # Constant time: the comparison is against a shared secret, and a short
    # circuit on the first wrong byte is a usable oracle (`NFR-SEC-01`).
    if not presented or not compare_digest(presented, expected):
        raise not_found("Not found.")

    redis: Redis = get_redis(settings.redis_url)
    async with session_scope(settings.database_url) as session:
        snapshot = await metrics_collector.collect(session, redis)

    return PlainTextResponse(
        content=metrics_collector.render(snapshot),
        # The 0.0.4 text format, which is what every Prometheus understands.
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )

