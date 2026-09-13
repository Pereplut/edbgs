"""When EDSM was last polled.

Implements the EDSM half of NFR-OPS-03 (`/healthz` reporting "last EDSM
poll") and feeds NFR-OPS-06's alert on a poll older than 18 hours.

Kept in Redis for the same reason as the EDDN heartbeat: the `worker`
process does the polling, `web` answers `/healthz`, and neither can see
inside the other. The TTL outlives the alert threshold so a stale stamp
eventually disappears instead of lingering as a reassuring lie.
"""

from __future__ import annotations

from datetime import UTC, datetime

from redis.asyncio import Redis

LAST_POLL_KEY = "edbgs:edsm:last_poll_at"
LAST_POLL_RESULT_KEY = "edbgs:edsm:last_poll_result"

# NFR-OPS-06 alerts above 18 h; the key outlives that so "never polled" and
# "polled long ago" stay distinguishable for a while.
STATUS_TTL_SECONDS = 48 * 3600


async def record_poll(
    redis: Redis, *, systems: int, written: int, failed: int, at: datetime | None = None
) -> None:
    """Stamp a completed poll cycle and what it did."""
    stamp = (at or datetime.now(UTC)).isoformat()
    await redis.set(LAST_POLL_KEY, stamp, ex=STATUS_TTL_SECONDS)
    await redis.set(
        LAST_POLL_RESULT_KEY,
        f"{systems} systems, {written} observations, {failed} failed",
        ex=STATUS_TTL_SECONDS,
    )


async def last_poll_age_seconds(redis: Redis) -> float | None:
    """Seconds since the last completed poll, or None if there has been none."""
    raw = await redis.get(LAST_POLL_KEY)
    if raw is None:
        return None
    text = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
    try:
        stamped = datetime.fromisoformat(text)
    except ValueError:
        return None
    if stamped.tzinfo is None:  # pragma: no cover - writer is UTC-aware
        stamped = stamped.replace(tzinfo=UTC)
    return (datetime.now(UTC) - stamped).total_seconds()


async def last_poll_result(redis: Redis) -> str | None:
    raw = await redis.get(LAST_POLL_RESULT_KEY)
    if raw is None:
        return None
    return raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
