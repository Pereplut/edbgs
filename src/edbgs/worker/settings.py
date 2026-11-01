"""arq worker configuration.

Implements NFR-OPS-01 (`worker` as one of the three long-lived processes)
and NFR-OPS-03 (structured startup/shutdown logging, plus the liveness
signal `/healthz` reports).

`ingest_upload` (Phase 2, extended in Phase 7) parses an upload `web` has
validated and enqueued — journals first, then any `Market.json` beside
them; `backfill_edsm_system` (Phase 3) seeds a newly monitored system
from EDSM; `poll_edsm` (Phase 4) refreshes every monitored system twice a
day (`FR-ING-07`). Tick detection and attribution rollups joined in Phases 5
and 6; `poll_tick_api` and `reconcile_tick_api` confirm those ticks against
the community API now that `OQ-02` is answered (`D-35`); `purge_raw_events_job`
drops expired raw-event partitions weekly (Phase 9, `FR-ING-12`)
(03-ARCHITECTURE.md "worker").

Run with: `arq edbgs.worker.settings.WorkerSettings`.
"""

from __future__ import annotations

import logging
from typing import Any

from arq import cron
from arq.connections import RedisSettings

from edbgs.logging import configure_logging
from edbgs.schema_gate import wait_for_schema
from edbgs.settings import get_settings
from edbgs.worker.jobs import (
    HEARTBEAT_INTERVAL_SECONDS,
    backfill_edsm_system,
    detect_and_resolve_ticks,
    expire_stale_missions,
    heartbeat,
    ingest_upload,
    poll_edsm,
    poll_tick_api,
    purge_raw_events_job,
    reconcile_tick_api,
    refresh_parse_failure_rate,
)

logger = logging.getLogger(__name__)

# Every 30 s, on the second and half-second marks.
_HEARTBEAT_SECONDS = {0, HEARTBEAT_INTERVAL_SECONDS}


async def startup(ctx: dict[str, Any]) -> None:
    settings = get_settings()
    configure_logging(settings.log_level, service="worker")
    logger.info("worker.startup", extra={"env": settings.env})
    # Before any `run_at_startup` cron fires. `web` owns the migration and
    # starts in parallel with this process, so on a deploy the schema is
    # often a few seconds behind the worker.
    await wait_for_schema(settings.database_url)


async def shutdown(ctx: dict[str, Any]) -> None:
    logger.info("worker.shutdown")


class WorkerSettings:
    """arq CLI reads this class's attributes to configure the worker pool."""

    functions: list[Any] = [
        ingest_upload,
        backfill_edsm_system,
        poll_edsm,
        poll_tick_api,
        reconcile_tick_api,
        purge_raw_events_job,
        refresh_parse_failure_rate,
        detect_and_resolve_ticks,
        expire_stale_missions,
    ]
    # `run_at_startup` means `/healthz` reports the worker as alive from the
    # moment it boots, not after the first 30-second tick.
    cron_jobs: list[Any] = [
        cron(heartbeat, second=_HEARTBEAT_SECONDS, run_at_startup=True),
        # `FR-ING-07`: twice daily. 03:17 and 15:17 rather than midnight
        # and noon, because every scheduled job in the world runs on the
        # hour and EDSM has enough of those already.
        #
        # `run_at_startup` because otherwise a fresh deployment reports
        # "EDSM has never been polled" for up to twelve hours, and the
        # external check (`NFR-OPS-06`) alerts on it — a false alarm on
        # every new install is exactly the thing that teaches an operator to
        # ignore the alert. The cycle is sequential and spaced, so paying it
        # on each worker restart is polite enough.
        cron(poll_edsm, hour={3, 15}, minute=17, second=0, run_at_startup=True),
        # Hourly: the tick itself is roughly daily, but journals arrive
        # late and out of order (`FR-ING-09`), so a tick can become
        # detectable hours after it happened.
        cron(detect_and_resolve_ticks, minute=7, second=0, run_at_startup=True),
        # The community tick API (`FR-BGS-07`, `OQ-02`, `D-35`). Every ten
        # minutes rather than the 60 s the service suggests for a live
        # display: what consumes a tick here is an hourly bucketing job, so
        # a boundary that is minutes old is worth exactly as much as a fresh
        # one, and this is a volunteer-run service. `run_at_startup` so a
        # new deployment confirms its ticks as soon as it comes up.
        cron(
            poll_tick_api,
            minute=set(range(0, 60, 10)),
            second=23,
            run_at_startup=True,
        ),
        # Daily, offset from the poll above. This one confirms ticks we
        # inferred *late*, which a latest-only poll structurally cannot
        # reach: journals arrive days after the session (`FR-ING-09`), and
        # by the time a boundary becomes inferrable the API's "latest" has
        # moved on several ticks.
        cron(reconcile_tick_api, hour=5, minute=13, second=0, run_at_startup=True),
        # Every five minutes, for `/healthz`'s parse-failure rate
        # (`NFR-OPS-04`, 05-API.md). Far finer than the hour it describes, so
        # the figure the external check reads is never meaningfully stale.
        cron(refresh_parse_failure_rate, minute=set(range(0, 60, 5)), second=41),
        # Weekly (`FR-ING-12`, `OQ-05`). The unit of work is a whole monthly
        # partition, so a daily run would find nothing to do on nearly every
        # day; weekly leaves a partition standing at most six days past
        # eligibility, well inside the slack a month-granular drop already
        # carries. Sunday early, away from the other crons.
        cron(purge_raw_events_job, weekday=6, hour=3, minute=19, second=0),
        # Daily. The grace period is ten days, so the hour does not matter.
        cron(expire_stale_missions, hour=4, minute=41, second=0),
    ]
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url)
    on_startup = startup
    on_shutdown = shutdown
