"""Worker jobs.

Implements the worker half of NFR-OPS-03 (`/healthz` reports the health of
the moving parts), NFR-OPS-06's liveness signal, and from Phase 2 the
journal ingestion job itself — `web` validates and enqueues, `worker`
parses, and no journal is ever parsed inside a request
(03-ARCHITECTURE.md "Processes").

The heartbeat is also what makes the `worker` container startable at all:
`arq` refuses to run with no function and no cron job registered, so a
worker with an empty job table crash-loops.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from redis.asyncio import Redis

from edbgs.bgs import attribution, conflicts, resolver, ticks
from edbgs.ingest.missions import expire_missions
from edbgs.ingest.monitoring import load_monitored_systems
from edbgs.ingest.parse_rate import (
    compute_parse_failure_rate,
    publish_parse_failure_rate,
)
from edbgs.ingest.pipeline import FileResult, ingest_journal_file
from edbgs.ingest.retention import purge_raw_events
from edbgs.ingest.upload import mark_finished, mark_running
from edbgs.logging import log_extra
from edbgs.market.ingest import apply_snapshot
from edbgs.market.parser import MarketParseError, parse_market_file
from edbgs.models.enums import JournalFileStatus, JournalSource, MarketSource
from edbgs.models.identity import Cmdr
from edbgs.models.ingest import IngestJob
from edbgs.models.session import session_scope
from edbgs.settings import get_settings
from edbgs.sources import status as edsm_status
from edbgs.sources.backfill import backfill_system
from edbgs.sources.edsm import EdsmClient
from edbgs.sources.tick_api import TickApiClient

logger = logging.getLogger(__name__)

ATTRIBUTION_TICKS = 20
"""How many recent ticks are re-attributed each cycle.

Bounded because a late upload can add activity to a tick from a fortnight
ago, but not to one from last year, and rewriting the whole history every
hour would be work with no reader. Raise it after a large backfill.
"""

HEARTBEAT_KEY = "edbgs:worker:heartbeat"
HEARTBEAT_INTERVAL_SECONDS = 30
# Long enough that a missed beat or two does not read as an outage, short
# enough that a dead worker stops answering well inside NFR-OPS-06's
# alerting window.
HEARTBEAT_TTL_SECONDS = 300


async def write_heartbeat(redis: Redis, *, at: datetime | None = None) -> str:
    """Record that the worker is alive. Returns the timestamp written."""
    stamp = (at or datetime.now(UTC)).isoformat()
    await redis.set(HEARTBEAT_KEY, stamp, ex=HEARTBEAT_TTL_SECONDS)
    return stamp


async def heartbeat(ctx: dict[str, Any]) -> str:
    """Cron entry point. `ctx["redis"]` is the pool arq already holds open."""
    redis: Redis = ctx["redis"]
    stamp = await write_heartbeat(redis)
    logger.debug("worker.heartbeat", extra={"at": stamp})
    return stamp


async def read_heartbeat_age_seconds(redis: Redis) -> float | None:
    """Seconds since the worker last checked in, or None if it has not.

    None covers both "never started" and "silent for longer than the TTL" —
    from the outside those are the same fact, and both mean the queue is not
    being drained.
    """
    raw = await redis.get(HEARTBEAT_KEY)
    if raw is None:
        return None
    text = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
    try:
        last = datetime.fromisoformat(text)
    except ValueError:
        return None
    if last.tzinfo is None:  # pragma: no cover - defensive; writer is UTC-aware
        last = last.replace(tzinfo=UTC)
    return (datetime.now(UTC) - last).total_seconds()


async def ingest_upload(
    ctx: dict[str, Any],
    job_id: int,
    files: list[dict[str, Any]],
    markets: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Parse an accepted batch of journals and market files (`FR-ING-04`, `UC-01` step 5).

    One arq task per *batch* rather than per file: the files are processed in
    sequence by a single writer, so the `ingest_job` row has one updater and
    needs no locking. File bytes travel in the task payload, which the
    per-file cap (`FR-ING-01`) bounds — there is no shared volume between
    `web` and `worker`, and introducing one to avoid a few megabytes through
    Redis would buy a cleanup problem instead.

    The job is retried on crash (`03-ARCHITECTURE.md` "Failure modes":
    "Worker crash mid-file: job retried; per-event dedup makes replay safe"),
    which is safe precisely because ingestion is idempotent (`FR-ING-08`).
    """
    settings = get_settings()
    redis: Redis | None = ctx.get("redis")
    results: list[FileResult] = []

    async with session_scope(settings.database_url) as session:
        job = await session.get(IngestJob, job_id)
        if job is None:
            logger.warning("ingest.job_missing", extra={"job_id": job_id})
            return {"job_id": job_id, "error": "job not found"}
        mark_running(job)

    for entry in files:
        filename = str(entry["filename"])
        try:
            async with session_scope(settings.database_url) as session:
                cmdr = await session.get(Cmdr, int(entry["cmdr_id"]))
                if cmdr is None:
                    results.append(
                        FileResult(
                            filename=filename,
                            status=JournalFileStatus.failed,
                            error="The commander this file belongs to no longer exists.",
                        )
                    )
                    continue

                # One transaction per file: a file that fails does not roll
                # back the ones already ingested beside it (`FR-ING-02`).
                results.append(
                    await ingest_journal_file(
                        session,
                        filename=filename,
                        data=bytes(entry["data"]),
                        uploaded_by=job.user_id,
                        cmdr=cmdr,
                        ingest_job_id=job_id,
                        # `journal_file.source` distinguishes an upload from
                        # a plugin batch (04-DATA-MODEL.md), which is what
                        # lets an admin invalidate one batch by its origin
                        # (`FR-ING-16`). Defaulted rather than required so a
                        # task enqueued by an older `web` still parses.
                        source=JournalSource(str(entry.get("source", "upload"))),
                        redis=redis,
                    )
                )
        except Exception as exc:  # noqa: BLE001 - one bad file must not kill the batch
            logger.exception("ingest.file_failed", extra=log_extra(filename=filename))
            results.append(
                FileResult(
                    filename=filename,
                    status=JournalFileStatus.failed,
                    error=f"{type(exc).__name__}: {exc}",
                )
            )

    # Markets last, and deliberately so: a `Market.json` for a station we
    # have never seen is refused because its carrier status is unknowable
    # (`FR-MKT-03`), and the journal uploaded beside it is what creates that
    # station. Parsing journals first means one batch containing both
    # succeeds, where the other order would reject the market and tell the
    # pilot to upload the journal they had just sent.
    for market in markets or []:
        results.append(
            await _ingest_market_file(
                settings.database_url,
                filename=str(market["filename"]),
                data=bytes(market["data"]),
            )
        )

    async with session_scope(settings.database_url) as session:
        job = await session.get(IngestJob, job_id)
        if job is not None:
            mark_finished(job, results, None)

    stored = sum(result.events_stored for result in results)
    logger.info(
        "ingest.job_finished",
        extra={"job_id": job_id, "files": len(results), "events_stored": stored},
    )
    return {
        "job_id": job_id,
        "files": len(results),
        "events_stored": stored,
        "per_file": [result.as_progress() for result in results],
    }


async def _ingest_market_file(
    database_url: str, *, filename: str, data: bytes
) -> FileResult:
    """Parse and store one `Market.json`, reporting it like any other file.

    One transaction per file, for the same reason journals get one: a market
    that fails must not roll back the files ingested beside it
    (`FR-ING-02`). The snapshot write itself is transactional inside that —
    `market_item` rows are deleted and reinserted together, so a reader never
    sees a half-replaced market.
    """
    try:
        snapshot = parse_market_file(data)
    except MarketParseError as exc:
        return FileResult(
            filename=filename,
            status=JournalFileStatus.rejected,
            error=str(exc),
        )

    try:
        async with session_scope(database_url) as session:
            outcome = await apply_snapshot(
                session,
                snapshot,
                source=MarketSource.journal,
                # No commander: a `Market.json` names none (`AcceptedMarket`).
                cmdr_id=None,
            )
    except Exception as exc:  # noqa: BLE001 - one bad file must not kill the batch
        logger.exception("market.file_failed", extra=log_extra(filename=filename))
        return FileResult(
            filename=filename,
            status=JournalFileStatus.failed,
            error=f"{type(exc).__name__}: {exc}",
        )

    if not outcome.stored:
        return FileResult(
            filename=filename,
            status=JournalFileStatus.rejected,
            error=outcome.message,
        )
    return FileResult(
        filename=filename,
        status=JournalFileStatus.done,
        events_read=outcome.item_count,
        events_stored=outcome.item_count,
        note=outcome.message,
    )


def tick_api_client() -> TickApiClient:
    """The tick API client a job uses, built from settings.

    A function rather than a module-level instance so a test can replace it
    and so each job gets a client carrying the current configuration — the
    EDSM client is reached the same way for the same reason.
    """
    settings = get_settings()
    return TickApiClient(
        base_url=settings.tick_api_url,
        timeout_seconds=settings.tick_api_timeout_seconds,
    )


async def poll_tick_api(ctx: dict[str, Any]) -> dict[str, Any]:
    """Confirm the latest community-API tick (`FR-BGS-07`, `OQ-02`, `D-35`).

    Cheap and frequent: one request, and either a tick of ours gets
    confirmed or a tick we could not have inferred gets recorded. It is
    deliberately *not* the only path — `reconcile_tick_api` below is what
    catches ticks we inferred late — because polling "latest" can only ever
    speak about the most recent one.

    A disabled or unreachable API is a no-op, not a failure: the inferred
    detector carries on and every view goes on marking its ticks
    provisional.
    """
    settings = get_settings()
    if not settings.tick_api_enabled:
        return {"skipped": "tick_api_enabled is false"}

    client = tick_api_client()
    async with session_scope(settings.database_url) as session:
        tick = await ticks.fetch_api_tick(session, client)

    if tick is None:
        return {"confirmed": None}
    return {
        "confirmed": tick.id,
        "source": tick.source.value,
        "window_start": tick.window_start.isoformat(),
    }


async def reconcile_tick_api(
    ctx: dict[str, Any], lookback_days: int | None = None
) -> dict[str, Any]:
    """Confirm every API tick over the last few days (`FR-BGS-07`).

    Journals arrive late and out of order (`FR-ING-09`), so a tick can
    become inferrable days after it happened — by which time the API's
    "latest" has moved on and `poll_tick_api` can no longer confirm it.
    This walks the same ground `detect_and_resolve_ticks` looks back over
    and confirms whatever it now finds. Idempotent, so running it daily
    costs one request and a handful of comparisons.
    """
    settings = get_settings()
    if not settings.tick_api_enabled:
        return {"skipped": "tick_api_enabled is false"}

    days = lookback_days or settings.tick_api_backfill_days
    since = datetime.now(UTC) - timedelta(days=days)
    client = tick_api_client()

    async with session_scope(settings.database_url) as session:
        result = await ticks.sync_api_ticks(session, client, since=since)

    return {
        "fetched": result.fetched,
        "confirmed": result.confirmed,
        "created": result.created,
        "error": result.failure,
    }


async def backfill_edsm_system(
    ctx: dict[str, Any], system_address: int, system_name: str | None = None
) -> dict[str, Any]:
    """Seed a newly monitored system from EDSM (`FR-MON-02`, `UC-04` step 5).

    Queued when an officer adds a system, so the system page is useful
    immediately rather than after the next tick. EDSM being slow or down is a
    typed failure recorded on the result, never an exception that retries
    forever against a service that is already struggling.
    """
    settings = get_settings()
    client = EdsmClient()

    async with session_scope(settings.database_url) as session:
        result = await backfill_system(
            session,
            client,
            system_address=system_address,
            system_name=system_name,
        )

    if not result.ok:
        logger.warning(
            "edsm.backfill_failed",
            extra={"system_address": system_address, "reason": result.error},
        )
    return {
        "system_address": result.system_address,
        "system_name": result.system_name,
        "factions_seen": result.factions_seen,
        "observations_written": result.observations_written,
        "error": result.error,
    }


async def poll_edsm(ctx: dict[str, Any]) -> dict[str, Any]:
    """Refresh every monitored system from EDSM (`FR-ING-07`).

    "EDSM `api-system-v1/factions` is polled twice daily for every monitored
    system, plus on demand after FR-MON-02." This is the twice-daily half;
    `backfill_edsm_system` is the on-demand half, and both share the same
    client and writer.

    Systems are polled **in sequence with a pause between them**, not
    concurrently. EDSM is a volunteer-run service and a deployment watching
    200 systems (`FR-MON-06`) firing 200 simultaneous requests twice a day
    would be indistinguishable from an attack. The cycle has hours of
    headroom, so there is nothing to gain by hurrying it.

    One system failing never ends the cycle: EDSM refusing a single name is
    the ordinary case, not an outage.
    """
    settings = get_settings()
    redis: Redis | None = ctx.get("redis")
    client = EdsmClient()

    async with session_scope(settings.database_url) as session:
        monitored = sorted(await load_monitored_systems(session))

    written = failed = 0
    for index, system_address in enumerate(monitored):
        if index:
            await asyncio.sleep(settings.edsm_poll_spacing_seconds)
        try:
            async with session_scope(settings.database_url) as session:
                result = await backfill_system(
                    session, client, system_address=system_address
                )
        except Exception:  # noqa: BLE001 - one system must not end the cycle
            logger.exception(
                "edsm.poll_system_failed", extra={"system_address": system_address}
            )
            failed += 1
            continue

        if result.ok:
            written += result.observations_written
        else:
            failed += 1
            logger.info(
                "edsm.poll_system_skipped",
                extra={"system_address": system_address, "reason": result.error},
            )

    if redis is not None:
        await edsm_status.record_poll(
            redis, systems=len(monitored), written=written, failed=failed
        )

    logger.info(
        "edsm.poll_finished",
        extra={"systems": len(monitored), "written": written, "failed": failed},
    )
    return {"systems": len(monitored), "observations_written": written, "failed": failed}


async def detect_and_resolve_ticks(
    ctx: dict[str, Any], lookback_hours: int = 96
) -> dict[str, Any]:
    """Infer ticks, resolve them, and reassign what depends on them.

    `FR-BGS-07` plus the reconciler 03-ARCHITECTURE.md requires. The three
    steps are one job because they are one idea: a newly detected tick
    changes which observations resolve into which bucket, and which activity
    rows belong to it. Splitting them would leave a window where the tick
    exists and nothing is assigned to it.

    The lookback is generous because journals arrive late (`FR-ING-09`): an
    upload from last week adds observations either side of a tick that was
    detected days ago, and the resolution has to be redone with them.
    """
    settings = get_settings()
    since = datetime.now(UTC) - timedelta(hours=lookback_hours)

    async with session_scope(settings.database_url) as session:
        detected = await ticks.detect_ticks(session, since=since)
        resolved = await resolver.resolve_all(session, since=since)
        reconciled = await resolver.reconcile(session)
        # Attribution runs last and in the same job because it reads what
        # the three steps above just wrote: the tick, its resolved deltas
        # and the activity rows now bucketed into it. Running it on its own
        # schedule would mean the panel is routinely one cycle behind the
        # numbers it is explaining (`FR-ATR-07`).
        attributed = await attribution.attribute_all(session, limit=ATTRIBUTION_TICKS)
        # Conflict score lines are keyed by tick, and at ingest time the
        # tick containing an observation has usually not been detected yet.
        # They are rebuilt here from the retained raw events (`D-08`), which
        # is also what moves them when a window is later corrected.
        conflict_days = await conflicts.backfill_conflict_days(session, since=since)
        gaps = await ticks.gaps_exceeding(session)

    if gaps:
        # 03-ARCHITECTURE.md names "no tick for > 36 h (Frontier
        # maintenance)" as an edge case to handle explicitly. Handling it
        # means saying so — a fabricated tick would be worse than a gap.
        logger.warning(
            "tick.gap_detected",
            extra={"gaps": [(start.isoformat(), end.isoformat()) for start, end in gaps]},
        )

    divergent = sum(result.cells_divergent for result in attributed)
    if divergent:
        # `FR-ATR-10`: flagged, never silently overwritten. The officer
        # review page is where this is acted on.
        logger.warning("attribution.cells_flagged", extra={"cells": divergent})

    logger.info(
        "tick.cycle_finished",
        extra={
            "detected": len(detected),
            "ticks_resolved": len(resolved),
            "ticks_attributed": len(attributed),
            "conflict_days": conflict_days,
            "activities_reassigned": reconciled.activities_reassigned,
        },
    )
    return {
        "detected": len(detected),
        "ticks_resolved": len(resolved),
        "cells_resolved": sum(result.cells_resolved for result in resolved),
        "cells_disputed": sum(result.cells_disputed for result in resolved),
        "ticks_attributed": len(attributed),
        "cells_attributed": sum(result.cells for result in attributed),
        "cells_divergent": divergent,
        "conflict_days": conflict_days,
        "activities_reassigned": reconciled.activities_reassigned,
        "mission_effects_reassigned": reconciled.mission_effects_reassigned,
        "tick_gaps": len(gaps),
    }


async def expire_stale_missions(ctx: dict[str, Any]) -> dict[str, Any]:
    """Mark unresolved missions expired once their grace period is over.

    `FR-ATR-05` / `AS-04`: `expires_at + 10 days`, falling back to
    `accepted_at + 10 days`. Daily is often enough — the grace period is ten
    days, so an hour's delay in noticing changes nothing.
    """
    settings = get_settings()
    async with session_scope(settings.database_url) as session:
        expired = await expire_missions(session)
    return {"expired": len(expired)}


async def purge_raw_events_job(ctx: dict[str, Any]) -> dict[str, Any]:
    """Drop raw-event partitions past the retention window (`FR-ING-12`).

    Weekly, not daily: the unit of work is a whole month's partition, so on
    27 days out of 28 a daily run would scan the partition list and find
    nothing droppable. Running weekly means a partition lives at most six
    days past the day it became eligible, which is inside the slack that
    dropping whole months already implies (`OQ-05`).

    `executed_by` is left null — this is the scheduled run, not an admin
    pressing the button, and the audit row says which by that absence.
    """
    settings = get_settings()
    async with session_scope(settings.database_url) as session:
        outcome = await purge_raw_events(
            session, retention_days=settings.raw_event_retention_days
        )
    return {
        "partitions_dropped": outcome.partitions_dropped,
        "rows_dropped": outcome.rows_dropped,
        "boundary": outcome.boundary.isoformat(),
    }


async def refresh_parse_failure_rate(ctx: dict[str, Any]) -> dict[str, Any]:
    """Publish the one-hour parse-failure rate for `/healthz` (`NFR-OPS-04`).

    Here rather than on the request: `/healthz` is polled on a schedule by the
    external check (`NFR-OPS-06`) and the figure behind this is a JSONB scan
    of `ingest_job`. A liveness endpoint that slows down as the deployment
    gets busier has its failure mode backwards, and would partly be measuring
    its own load.

    Every five minutes, which is far finer than the hour it describes.
    """
    settings = get_settings()
    redis: Redis = ctx["redis"]
    async with session_scope(settings.database_url) as session:
        rate = await compute_parse_failure_rate(session)
    await publish_parse_failure_rate(redis, rate)
    return {"parse_failure_rate_1h": rate}


__all__ = [
    "HEARTBEAT_INTERVAL_SECONDS",
    "HEARTBEAT_KEY",
    "HEARTBEAT_TTL_SECONDS",
    "backfill_edsm_system",
    "detect_and_resolve_ticks",
    "expire_stale_missions",
    "heartbeat",
    "ingest_upload",
    "poll_edsm",
    "poll_tick_api",
    "purge_raw_events_job",
    "read_heartbeat_age_seconds",
    "refresh_parse_failure_rate",
    "reconcile_tick_api",
    "tick_api_client",
    "write_heartbeat",
]