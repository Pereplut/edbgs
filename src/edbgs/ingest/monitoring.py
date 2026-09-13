"""The monitored-system filter.

Implements FR-MON-05 ("the effective ingest filter is the union of monitored
systems across all squadrons"), FR-ING-10 and `D-09`. Stage 5 of the
pipeline.

The set is cached in Redis and invalidated on change (03-ARCHITECTURE.md
Stage 5) because every non-position event in every file is tested against
it, and a query per event would dominate ingestion. The cache is an
optimisation only: a miss falls back to the database, so a cold or
unreachable Redis makes ingestion slower and never wrong.
"""

from __future__ import annotations

import json
import logging

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.models.galaxy import MonitoredSystem
from edbgs.models.tenancy import Squadron

logger = logging.getLogger(__name__)

CACHE_KEY = "edbgs:monitored_systems"
CACHE_TTL_SECONDS = 300


async def load_monitored_systems(session: AsyncSession) -> set[int]:
    """The union of monitored systems across every live squadron.

    A system removed from monitoring (`removed_at`) stops being ingested but
    keeps its history (`FR-MON-03`), and a soft-deleted squadron stops
    contributing to the filter at all.
    """
    statement = (
        select(MonitoredSystem.system_address)
        .join(Squadron, Squadron.id == MonitoredSystem.squadron_id)
        .where(MonitoredSystem.removed_at.is_(None), Squadron.deleted_at.is_(None))
        .distinct()
    )
    return {int(row[0]) for row in await session.execute(statement)}


async def get_monitored_systems(
    session: AsyncSession, redis: Redis | None = None
) -> set[int]:
    """The monitored set, from cache when available."""
    if redis is None:
        return await load_monitored_systems(session)

    try:
        cached = await redis.get(CACHE_KEY)
    except Exception as exc:  # noqa: BLE001 - cache is an optimisation, never a dependency
        logger.warning("monitoring.cache_read_failed", extra={"error": str(exc)})
        return await load_monitored_systems(session)

    if cached is not None:
        try:
            raw = cached.decode("utf-8") if isinstance(cached, bytes) else str(cached)
            return {int(value) for value in json.loads(raw)}
        except (ValueError, TypeError):
            logger.warning("monitoring.cache_corrupt")

    systems = await load_monitored_systems(session)
    try:
        await redis.set(CACHE_KEY, json.dumps(sorted(systems)), ex=CACHE_TTL_SECONDS)
    except Exception as exc:  # noqa: BLE001 - see above
        logger.warning("monitoring.cache_write_failed", extra={"error": str(exc)})
    return systems


async def invalidate_cache(redis: Redis | None) -> None:
    """Drop the cached set. Called whenever the monitoring list changes."""
    if redis is None:
        return
    try:
        await redis.delete(CACHE_KEY)
    except Exception as exc:  # noqa: BLE001 - see above
        logger.warning("monitoring.cache_invalidate_failed", extra={"error": str(exc)})
