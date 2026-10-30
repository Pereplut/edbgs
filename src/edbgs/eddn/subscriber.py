"""The EDDN subscriber process.

Implements FR-ING-06 and the `eddn` process of NFR-OPS-01: connect,
decompress, validate, filter, write observations, reconnect with backoff.
`UC-14` is what it is for — "a monitored system nobody in the squadron
visited gets updated presences from EDDN".

The loop is deliberately dull. Everything it does per message is bounded and
allocation-free beyond the message itself, because 06-PLAN.md asks for flat
memory over 24 h under full relay load and the only way to get that is to
keep nothing.

Three things it does *not* do, each on purpose:

- it never logs per message (the relay carries millions a day; counters go
  to Redis and `/healthz` reports them);
- it never lets one bad message end the loop — a public firehose contains
  malformed frames, and surviving them is the job;
- it never writes commodity, outfitting or shipyard payloads. Those schemas
  are subscribed and counted now (`FR-ING-06`) but their tables arrive in
  Phase 7, so storing them would mean inventing a shape the spec has not
  settled.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
from collections import Counter
from datetime import UTC, datetime
from typing import Any

from redis.asyncio import Redis

from edbgs.eddn import status
from edbgs.eddn.relay import RelayStalled, backoff_delay, receive_frames, relay_socket
from edbgs.eddn.schemas import COMMODITY_SCHEMA as COMMODITY
from edbgs.eddn.schemas import JOURNAL_SCHEMA as JOURNAL
from edbgs.eddn.schemas import DecodeError, decode, is_accepted
from edbgs.ingest.eddn_ingest import MessageOutcome, ingest_eddn_message
from edbgs.ingest.monitoring import load_monitored_systems
from edbgs.logging import configure_logging
from edbgs.market.eddn import CommodityIndex, snapshot_from_commodity_message
from edbgs.market.ingest import MarketIngestResult, apply_snapshot
from edbgs.market.queries import monitored_market_ids
from edbgs.models.enums import MarketSource
from edbgs.models.session import get_engine, session_scope
from edbgs.schema_gate import wait_for_schema
from edbgs.settings import Settings, get_settings

logger = logging.getLogger(__name__)

# How often the monitored set is refreshed from the database. The filter is
# the hot path — every message is tested against it — so it is held in
# memory and refreshed on a timer rather than queried per message
# (03-ARCHITECTURE.md Stage 5, `NFR-PERF-03`).
MONITORED_REFRESH_SECONDS = 60.0

# How often counters and the heartbeat are flushed to Redis. Per-message
# writes would make Redis the bottleneck for a firehose — and the
# heartbeat only has to be finer-grained than NFR-OPS-06's one-hour
# alerting threshold, which ten seconds comfortably is.
STATUS_FLUSH_SECONDS = 10.0


class Subscriber:
    """One relay connection and the state it needs. Nothing accumulates."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.counters: Counter[str] = Counter()
        self.monitored: set[int] = set()
        # Symbol-to-id map for `commodity/3`, which carries no numeric
        # commodity id (`D-31`). Bounded by the commodities in the game,
        # not by the messages seen, so it does not grow with traffic.
        self.commodities = CommodityIndex()
        # `commodity/3` carries no `SystemAddress`, so the monitoring
        # filter is applied to `marketId` instead — the only key the
        # message offers (`D-31`, domain rule 1). Held in memory for the
        # same reason `monitored` is: it is the hot path.
        self.monitored_markets: set[int] = set()
        # Set by the loop, cleared by the flush: the heartbeat says "messages
        # are arriving", not "this exact message arrived at this instant".
        self.saw_message = False
        self._monitored_loaded_at = 0.0
        self._status_flushed_at = 0.0

    async def refresh_monitored(self, *, force: bool = False) -> None:
        """Reload the monitored set if it is stale.

        A system added while the subscriber is running must start being
        ingested without a restart, which is what the refresh is for
        (`FR-MON-05`).
        """
        now = asyncio.get_running_loop().time()
        if not force and now - self._monitored_loaded_at < MONITORED_REFRESH_SECONDS:
            return
        async with session_scope(self.settings.database_url) as session:
            self.monitored = await load_monitored_systems(session)
            # Refreshed on the same timer: a `Market.json` uploaded while the
            # subscriber is running introduces commodities that EDDN messages
            # can then be resolved against, and a newly docked station makes
            # its market interesting. Neither should need a restart.
            await self.commodities.refresh(session)
            self.monitored_markets = await monitored_market_ids(session, self.monitored)
        self._monitored_loaded_at = now
        logger.info(
            "eddn.monitored_refreshed",
            extra={
                "systems": len(self.monitored),
                "stations": len(self.monitored_markets),
                "commodities": len(self.commodities),
            },
        )

    async def flush_status(self, redis: Redis, *, force: bool = False) -> None:
        """Push counters and the heartbeat to Redis, in a batch.

        Both are throttled together. A heartbeat per message would put a
        Redis round trip in the hot path of a firehose for no benefit: the
        alert it feeds fires at an hour (`NFR-OPS-06`), so ten-second
        resolution is already three hundred times finer than needed.
        """
        now = asyncio.get_running_loop().time()
        if not force and now - self._status_flushed_at < STATUS_FLUSH_SECONDS:
            return
        if self.saw_message:
            await status.record_message(redis)
            self.saw_message = False
        for reason, amount in self.counters.items():
            if amount:
                await status.bump(redis, reason, amount)
        self.counters.clear()
        self._status_flushed_at = now

    async def handle(self, frame: bytes) -> None:
        """Decode and process one frame. Never raises."""
        try:
            message = decode(frame)
        except DecodeError:
            self.counters["undecodable"] += 1
            return

        if not is_accepted(f"https://eddn.edcd.io/schemas/{message.schema}"):
            self.counters["schema_ignored"] += 1
            return

        if message.schema == COMMODITY:
            await self.handle_commodity(message.message)
            return

        if message.schema != JOURNAL:
            # `outfitting/2` and `shipyard/2` remain subscribed and counted
            # (`FR-ING-06`) and unstored: `FR-MKT-07` is a P2 requirement and
            # 06-PLAN.md defers it past v1, so there is still no table to put
            # them in and no page that would read one.
            self.counters[f"deferred:{message.schema}"] += 1
            return

        try:
            async with session_scope(self.settings.database_url) as session:
                outcome = await ingest_eddn_message(
                    session, message, monitored=self.monitored
                )
        except Exception:  # noqa: BLE001 - one bad message must not end the loop
            logger.exception("eddn.message_failed", extra={"schema": message.schema})
            self.counters["failed"] += 1
            return

        self.counters[outcome.reason] += 1

    async def handle_commodity(self, payload: dict[str, Any]) -> None:
        """Store one `commodity/3` market (`FR-ING-06`, `FR-MKT-01`).

        Everything that can be decided without a database round trip is
        decided first: a message whose commodities are all unknown, or which
        does not parse, never opens a session. On a firehose that is the
        difference between a connection per message and a connection per
        *relevant* message.
        """
        market_id = payload.get("marketId")
        if not isinstance(market_id, int):
            self.counters["market:unparseable"] += 1
            return
        if market_id not in self.monitored_markets:
            # The overwhelming majority of the relay, discarded without a
            # session, an allocation or a log line.
            self.counters["market:not_monitored"] += 1
            return

        snapshot, unknown = snapshot_from_commodity_message(
            payload, index=self.commodities
        )
        if unknown:
            # Counted rather than logged: until somebody uploads a
            # `Market.json`, every commodity is unknown and this would be
            # one log line per line of every market on the relay (`D-31`).
            self.counters["market:unknown_commodity"] += unknown
        if snapshot is None:
            self.counters["market:unresolvable"] += 1
            return

        try:
            async with session_scope(self.settings.database_url) as session:
                outcome = await apply_snapshot(
                    session,
                    snapshot,
                    source=MarketSource.eddn,
                    # The uploader is a stranger; their id is used for
                    # deduplication only and is never stored
                    # (03-ARCHITECTURE.md Stage 1).
                    cmdr_id=None,
                    monitored=self.monitored,
                )
        except Exception:  # noqa: BLE001 - one bad message must not end the loop
            logger.exception("eddn.market_failed", extra={"schema": COMMODITY})
            self.counters["market:failed"] += 1
            return

        self.counters[f"market:{outcome.reason}"] += 1
        if outcome.reason == MarketIngestResult.STORED:
            self.saw_message = True

    async def run_once(self, redis: Redis) -> None:
        """One connection's lifetime: connect, consume, return on failure."""
        url = self.settings.eddn_relay_url
        stall = self.settings.eddn_stall_seconds

        async with relay_socket(url, receive_timeout_seconds=stall) as socket:
            await status.record_connected(redis)
            logger.info("eddn.connected", extra={"relay": url})
            try:
                async for frame in receive_frames(socket, stall_seconds=stall):
                    self.saw_message = True
                    await self.handle(frame)
                    await self.refresh_monitored()
                    await self.flush_status(redis)
            finally:
                await self.flush_status(redis, force=True)
                await status.record_disconnected(redis)


async def run(stop_after_seconds: float | None = None) -> None:
    """The process entry point: reconnect forever, with backoff.

    `stop_after_seconds` exists for tests and for a supervised smoke run; a
    deployment passes nothing and the loop ends only on a signal.
    """
    settings = get_settings()
    configure_logging(settings.log_level, service="eddn")
    logger.info("eddn.startup", extra={"env": settings.env, "relay": settings.eddn_relay_url})
    # `web` applies the migration and this process starts alongside it, so
    # the schema can be seconds behind. Connecting to the relay first would
    # mean dropping live messages while the database caught up.
    await wait_for_schema(settings.database_url)

    subscriber = Subscriber(settings)
    redis: Redis = Redis.from_url(settings.redis_url)

    stop_event = asyncio.Event()
    _install_signal_handlers(stop_event)
    started = datetime.now(UTC)

    attempt = 0
    try:
        await subscriber.refresh_monitored(force=True)
        while not stop_event.is_set():
            if stop_after_seconds is not None:
                elapsed = (datetime.now(UTC) - started).total_seconds()
                if elapsed >= stop_after_seconds:
                    break
            try:
                connection = asyncio.create_task(subscriber.run_once(redis))
                waiter = asyncio.create_task(stop_event.wait())
                done, pending = await asyncio.wait(
                    {connection, waiter}, return_when=asyncio.FIRST_COMPLETED
                )
                for task in pending:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                for task in done:
                    if task is connection:
                        task.result()
                attempt = 0
            except RelayStalled as exc:
                # Expected and routine: the relay goes quiet, and a quiet
                # socket is a broken one (03-ARCHITECTURE.md).
                attempt += 1
                logger.warning("eddn.stalled", extra={"reason": str(exc)})
            except Exception as exc:  # noqa: BLE001 - the loop outlives any failure
                attempt += 1
                logger.exception("eddn.connection_failed", extra={"error": str(exc)})

            if stop_event.is_set():
                break
            if attempt:
                delay = backoff_delay(attempt)
                logger.info("eddn.reconnecting", extra={"attempt": attempt, "delay": delay})
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop_event.wait(), timeout=delay)
    finally:
        await subscriber.flush_status(redis, force=True)
        await status.record_disconnected(redis)
        await redis.aclose()
        await get_engine(settings.database_url).dispose()
        logger.info("eddn.shutdown", extra={"counters": dict(subscriber.counters)})


def _install_signal_handlers(stop_event: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        # Not every platform supports these (notably Windows for SIGTERM);
        # container stop still reaches the process via the default handler.
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop_event.set)


def main() -> None:
    asyncio.run(run())


__all__ = ["MessageOutcome", "Subscriber", "main", "run"]
