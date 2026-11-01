"""The one-hour parse-failure rate.

05-API.md names `parse_failure_rate_1h` in `/healthz`'s shape and
`NFR-OPS-04` asks for a parse-failure signal. Both read the same number, and
it lives here rather than in `edbgs.metrics` for two reasons.

It is an **ingest statistic**, not a rendering concern: `metrics` is about
turning numbers into the exposition format, and this is one of the numbers.

And putting it in `metrics` created a circular import - `metrics` reads the
worker's heartbeat from `edbgs.worker.jobs`, so a worker job importing back
from `metrics` made every entry point fail with "partially initialized
module". `mypy --strict` passed that quite happily, which is worth
remembering: a type checker is not an import checker.
"""

from __future__ import annotations

import logging

from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# The one-hour parse-failure rate (05-API.md's `/healthz` shape). Published
# to Redis by a worker job rather than computed on the request, because
# `/healthz` is polled on a schedule by the external check (`NFR-OPS-06`) and
# the aggregate behind this number is a JSONB scan of `ingest_job`. A health
# endpoint that gets slower the busier the deployment is has the failure mode
# exactly backwards - and it would be measuring its own load.
PARSE_RATE_KEY = "edbgs:ingest:parse_failure_rate_1h"

# Longer than the window it describes, so a stale value is still
# distinguishable from no value for a while, then collapses to absent rather
# than lying indefinitely. Same reasoning as `eddn.status.STATUS_TTL_SECONDS`.
PARSE_RATE_TTL_SECONDS = 3 * 3600


async def compute_parse_failure_rate(session: AsyncSession) -> float | None:
    """Fraction of lines offered in the last hour that failed to parse.

    `None`, not 0.0, when nothing was ingested in the window: a rate over no
    data is undefined, and reporting a comfortable zero for "nobody uploaded
    anything" is the silent staleness `NFR-OPS-06` exists to catch.

    The denominator is lines *offered* - parsed plus malformed - because a
    malformed line never becomes an event and so never reaches `events_read`.
    """
    row = (
        await session.execute(
            text(
                "SELECT "
                "coalesce(sum((entry->>'malformed_lines')::bigint), 0) AS bad, "
                "coalesce(sum((entry->>'events_read')::bigint), 0) AS parsed "
                "FROM ingest_job, jsonb_array_elements("
                "coalesce(progress->'per_file', '[]'::jsonb)) entry "
                "WHERE ingest_job.finished_at >= now() - interval '1 hour'"
            )
        )
    ).one()
    bad, parsed = int(row[0]), int(row[1])
    offered = bad + parsed
    return None if offered == 0 else bad / offered


async def publish_parse_failure_rate(redis: Redis, rate: float | None) -> None:
    """Store the rate for `/healthz` to read, or clear it when undefined."""
    if rate is None:
        await redis.delete(PARSE_RATE_KEY)
        return
    await redis.set(PARSE_RATE_KEY, repr(rate), ex=PARSE_RATE_TTL_SECONDS)


async def read_parse_failure_rate(redis: Redis) -> float | None:
    """The published rate, or None when it was never published or has aged out."""
    raw = await redis.get(PARSE_RATE_KEY)
    if raw is None:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        logger.warning("metrics.parse_rate_unparseable", extra={"raw": str(raw)})
        return None
