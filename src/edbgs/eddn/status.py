"""What the `eddn` process tells the rest of the system about itself.

Implements the EDDN half of NFR-OPS-03 (`/healthz` reporting connection age)
and feeds NFR-OPS-06's external alert. The `eddn` container has no HTTP
surface of its own, and `web` cannot see inside it, so the two communicate
through Redis: the subscriber writes a heartbeat on every message and
`/healthz` reads its age.

Every key carries a TTL comfortably longer than the alert threshold, so a
dead subscriber's last heartbeat expires rather than lingering as a
misleading "it was fine an hour ago". Counters are cumulative and cheap —
the relay carries millions of messages a day and per-message logging would
be its own outage (03-ARCHITECTURE.md Stage 1b: "count them in metrics
rather than logging each").
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from redis.asyncio import Redis

logger = logging.getLogger(__name__)

LAST_MESSAGE_KEY = "edbgs:eddn:last_message_at"
CONNECTED_KEY = "edbgs:eddn:connected_at"
COUNTER_PREFIX = "edbgs:eddn:count:"

# NFR-OPS-06 alerts when the last message is older than 1 h; the key must
# outlive that so "no key" and "old key" are distinguishable for a while,
# and then collapse to the same thing rather than lying indefinitely.
STATUS_TTL_SECONDS = 6 * 3600


@dataclass(frozen=True, slots=True)
class EddnStatus:
    """What `/healthz` reports about the subscriber."""

    connected: bool
    last_message_age_seconds: float | None
    connected_age_seconds: float | None
    counters: dict[str, int]


async def record_message(redis: Redis, *, at: datetime | None = None) -> None:
    """Stamp the arrival of a relay message."""
    stamp = (at or datetime.now(UTC)).isoformat()
    await redis.set(LAST_MESSAGE_KEY, stamp, ex=STATUS_TTL_SECONDS)


async def record_connected(redis: Redis, *, at: datetime | None = None) -> None:
    """Stamp a successful subscription to the relay."""
    stamp = (at or datetime.now(UTC)).isoformat()
    await redis.set(CONNECTED_KEY, stamp, ex=STATUS_TTL_SECONDS)


async def record_disconnected(redis: Redis) -> None:
    """Clear the connection stamp when the socket is torn down."""
    await redis.delete(CONNECTED_KEY)


async def bump(redis: Redis, reason: str, amount: int = 1) -> None:
    """Increment a message-outcome counter (`stored`, `not_live`, ...)."""
    key = f"{COUNTER_PREFIX}{reason}"
    await redis.incrby(key, amount)
    await redis.expire(key, STATUS_TTL_SECONDS)


async def read_status(redis: Redis) -> EddnStatus:
    """Read the subscriber's status for `/healthz`."""
    last_message = await _age(redis, LAST_MESSAGE_KEY)
    connected = await _age(redis, CONNECTED_KEY)

    counters: dict[str, int] = {}
    async for key in redis.scan_iter(match=f"{COUNTER_PREFIX}*", count=100):
        name = (key.decode() if isinstance(key, bytes) else str(key)).removeprefix(
            COUNTER_PREFIX
        )
        raw = await redis.get(key)
        if raw is None:
            continue
        try:
            counters[name] = int(raw)
        except (TypeError, ValueError):
            continue

    return EddnStatus(
        connected=connected is not None,
        last_message_age_seconds=last_message,
        connected_age_seconds=connected,
        counters=counters,
    )


async def _age(redis: Redis, key: str) -> float | None:
    raw = await redis.get(key)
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
