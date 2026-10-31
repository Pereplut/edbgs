"""Read-only maintenance mode.

Implements the second half of `NFR-OPS-07` ("a documented read-only
maintenance mode covers migrations") and Phase 9's acceptance bullet,
"Maintenance mode serves a read-only notice while a migration runs, and
ingestion resumes from the plugin spool afterwards without loss".

**What "read-only" means here**, since the requirement does not spell it out
and the two possible readings differ in the field (`D-37`): reads keep being
served and every state-changing request is refused. `GET` and `HEAD` pass
through with a banner on the page; `POST`, `PUT`, `PATCH` and `DELETE` get a
`503` with `Retry-After`. The alternative - refusing everything - would turn a
two-minute migration into a two-minute outage for pilots who only wanted to
look at a system page, and most migrations do not change the shape of what
those pages read.

**Why `503` and not `423` or `409`.** The plugin classifies `429` and
anything `>= 500` as retryable and everything else in the 4xx range as a
refusal to be dropped (`plugin/sich/client.py`, `classify`). A `423 Locked`
would therefore be read as "this batch is bad", and the batch would be
discarded - losing exactly the data the acceptance bullet says must survive.
`503` makes the plugin spool and replay when maintenance ends, with no
plugin change at all. Nothing here is a free choice; the status is dictated by
a classifier that already shipped.

**The toggle is a Redis key, not an environment variable.** A setting would
need the container recreated to change, and recreating `web` is what triggers
`alembic upgrade head` on start - so turning maintenance *on* would run the
migration you were trying to gate. The key is set and cleared from outside
with `redis-cli` and needs no restart. `EDBGS_MAINTENANCE_MODE=true` is kept
as a static override for bringing a deployment up already closed.

**It fails open.** If Redis cannot be reached, requests are served normally.
A maintenance flag that cannot be read is not evidence of maintenance, and
failing closed would mean a Redis blip takes the site down with no way to
turn it back on - the one state from which nothing can recover it.
"""

from __future__ import annotations

import asyncio
import logging
from time import monotonic
from typing import Final

from redis.asyncio import Redis

logger = logging.getLogger(__name__)

# Namespaced like the worker's heartbeat key, so one `KEYS edbgs:*` shows an
# operator everything this deployment keeps in Redis.
MAINTENANCE_KEY: Final = "edbgs:maintenance"

# Methods that may proceed. Everything else is a write as far as this is
# concerned - including a form post that happens to change nothing, because
# deciding that per route would mean a list to keep in sync with the routers.
READ_METHODS: Final = frozenset({"GET", "HEAD", "OPTIONS"})

# Paths that must keep working while closed, by prefix.
#
# `/healthz` because the external check (`NFR-OPS-06`) polls it and an alert
# storm during planned maintenance trains whoever is on call to ignore the
# alerts (`D-24`'s argument, applied here). `/static` because the notice page
# needs its stylesheet, and a notice that renders unstyled looks like the
# crash it is meant to replace. `/login` and `/logout` are deliberately *not*
# exempt: signing in is a write (it mints a session) and a migration is a bad
# moment to be issuing them.
ALWAYS_ALLOWED: Final = ("/healthz", "/static")

RETRY_AFTER_SECONDS: Final = 120

# How long one Redis answer is reused. Short enough that `maintenance-on` is
# effectively immediate, long enough that a Redis outage cannot put a connect
# timeout on every request (see `is_enabled`).
FLAG_CACHE_SECONDS: Final = 2.0

# The hard ceiling on one probe. A flag lookup sits on the request path, so
# it must never add more than a few milliseconds no matter what Redis is
# doing; a local Redis answers an EXISTS in well under this.
PROBE_TIMEOUT_SECONDS: Final = 0.1

_cached_at: float | None = None
_cached_value: bool = False
# True while one coroutine is probing, so the rest answer from the last known
# value rather than piling up behind it.
_probing: bool = False

NOTICE = (
    "Sich is in read-only maintenance while a database migration runs. "
    "Pages still work; anything that would change data is paused. "
    "Uploads and the EDMC plugin resume by themselves afterwards - nothing "
    "is lost."
)


def forget_cached_flag() -> None:
    """Drop the cached answer.

    Called by `enable`/`disable` so a toggle made in this process takes effect
    at once rather than after `FLAG_CACHE_SECONDS`, and by tests, which would
    otherwise see one test's flag leak into the next.
    """
    global _cached_at, _cached_value, _probing
    _cached_at, _cached_value = None, False
    _probing = False


async def is_enabled(redis: Redis, *, static_override: bool = False) -> bool:
    """True when the deployment is closed for writes.

    `static_override` is `settings.maintenance_mode` and wins outright, so a
    deployment can be brought up already closed without Redis having to be
    reachable first.

    The answer is cached for `FLAG_CACHE_SECONDS`, which bounds what this
    costs when Redis is slow or gone: one probe per interval per process
    rather than one per request. The load test is why. With Redis
    unreachable, the default client settings put ~2.3 s of DNS and connect
    timeout on *every* page render - a 25 ms page became 2.3 s, and 20
    concurrent users serialised into 45 s. Failing open is right (`D-37`);
    failing open slowly is not. The cost is that a toggle takes up to two
    seconds to be seen in another process, which for an operation whose next
    step is "run a migration" is nothing.
    """
    if static_override:
        return True

    global _cached_at, _cached_value, _probing
    now = monotonic()
    if _cached_at is not None and now - _cached_at < FLAG_CACHE_SECONDS:
        return _cached_value

    # Single-flight. A TTL cache alone is not enough and the load test showed
    # why: 20 concurrent requests all miss an expired cache at the same
    # instant and all probe, so an unreachable Redis still cost every one of
    # them a full timeout (p95 3.4 s). While one probe is in flight the rest
    # answer from the last known value instead of queueing behind it. A plain
    # flag rather than an `asyncio.Lock` because a module-level lock binds to
    # the first event loop that uses it, and the test suite gives every test
    # its own.
    if _probing:
        return _cached_value

    _probing = True
    try:
        # A hard ceiling on top of the client's own socket timeouts. This is
        # a flag lookup on the request path: it must never be able to add
        # more than a few milliseconds, whatever Redis is doing. Worst case
        # is now one request waiting `PROBE_TIMEOUT_SECONDS` per
        # `FLAG_CACHE_SECONDS`, with every other request unblocked.
        value = int(
            await asyncio.wait_for(
                redis.exists(MAINTENANCE_KEY), PROBE_TIMEOUT_SECONDS
            )
        ) > 0
    # Broad on purpose: redis-py raises several unrelated exception types for
    # "cannot reach it", and `wait_for` adds `TimeoutError`. The right answer
    # to every one of them is to serve the request. Warning rather than
    # error, because a Redis outage is already reported by `/healthz`.
    except Exception:
        _cached_at, _cached_value = now, False
        logger.warning("maintenance.flag_unreadable", exc_info=True)
        return False
    finally:
        _probing = False

    _cached_at, _cached_value = now, value
    return value


def blocks(method: str, path: str) -> bool:
    """Whether maintenance mode should refuse this request.

    Pure, so the policy is testable without Redis or an app - and the policy
    is the part worth being sure about.
    """
    if any(path == allowed or path.startswith(allowed + "/") for allowed in ALWAYS_ALLOWED):
        return False
    return method.upper() not in READ_METHODS


async def enable(redis: Redis) -> None:
    """Close the deployment for writes. Idempotent."""
    await redis.set(MAINTENANCE_KEY, "1")
    forget_cached_flag()
    logger.warning("maintenance.enabled")


async def disable(redis: Redis) -> None:
    """Reopen. Idempotent, including when it was never enabled."""
    await redis.delete(MAINTENANCE_KEY)
    forget_cached_flag()
    logger.warning("maintenance.disabled")
