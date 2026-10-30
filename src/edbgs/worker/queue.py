"""Enqueuing work from the `web` process.

`web` never parses a journal inline (03-ARCHITECTURE.md "Processes"); it
validates an upload and puts it on the queue. This module is the only place
that connects to Redis as a *producer*, so there is one answer to "what
happens when the queue is unreachable".

That answer is: the caller is told, and nothing is silently lost. An upload
whose job cannot be enqueued must not report success — a spinner that can
never resolve is a bug (CLAUDE.md), and so is a job row that no worker will
ever pick up.
"""

from __future__ import annotations

import logging
from typing import Any

from arq import create_pool
from arq.connections import ArqRedis, RedisSettings

from edbgs.settings import Settings

logger = logging.getLogger(__name__)

INGEST_UPLOAD = "ingest_upload"
BACKFILL_EDSM_SYSTEM = "backfill_edsm_system"


class QueueUnavailableError(Exception):
    """Redis could not be reached to enqueue work."""


async def enqueue_upload(
    settings: Settings,
    *,
    job_id: int,
    files: list[dict[str, Any]],
    markets: list[dict[str, Any]] | None = None,
) -> str | None:
    """Queue an accepted upload batch. Returns the arq job id.

    `files` are journals and `markets` are `Market.json` snapshots. They
    travel in one task because they share one `ingest_job` row, and a row
    with two writers would need locking to report progress correctly
    (03-ARCHITECTURE.md "Processes").

    Opens a connection per enqueue rather than holding a pool on the app:
    uploads are rare compared to page views, and a pool that has to survive
    a Redis restart is more machinery than the traffic justifies.
    """
    try:
        pool: ArqRedis = await create_pool(RedisSettings.from_dsn(settings.redis_url))
    except Exception as exc:  # noqa: BLE001 - surfaced to the uploader, never swallowed
        logger.exception("queue.unavailable", extra={"job_id": job_id})
        raise QueueUnavailableError(str(exc)) from exc

    try:
        enqueued = await pool.enqueue_job(INGEST_UPLOAD, job_id, files, markets or [])
    except Exception as exc:  # noqa: BLE001 - see above
        logger.exception("queue.enqueue_failed", extra={"job_id": job_id})
        raise QueueUnavailableError(str(exc)) from exc
    finally:
        await pool.aclose()

    logger.info(
        "queue.enqueued",
        extra={
            "job_id": job_id,
            "files": len(files),
            "markets": len(markets or []),
            "arq_job": getattr(enqueued, "job_id", None),
        },
    )
    return getattr(enqueued, "job_id", None)


async def enqueue_edsm_backfill(
    settings: Settings, *, system_address: int, system_name: str | None
) -> str | None:
    """Queue an EDSM backfill for a newly monitored system (`FR-MON-02`).

    Unlike an upload, a failure here is not fatal to the officer's action:
    the system is monitored either way, and the backfill can be retried. The
    caller logs and carries on rather than refusing the add.
    """
    try:
        pool: ArqRedis = await create_pool(RedisSettings.from_dsn(settings.redis_url))
    except Exception as exc:  # noqa: BLE001 - reported to the caller, never swallowed
        raise QueueUnavailableError(str(exc)) from exc

    try:
        enqueued = await pool.enqueue_job(BACKFILL_EDSM_SYSTEM, system_address, system_name)
    except Exception as exc:  # noqa: BLE001 - see above
        raise QueueUnavailableError(str(exc)) from exc
    finally:
        await pool.aclose()

    logger.info(
        "queue.edsm_backfill_enqueued",
        extra={"system_address": system_address, "system_name": system_name},
    )
    return getattr(enqueued, "job_id", None)
