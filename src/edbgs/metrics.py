"""Prometheus metrics.

Implements `NFR-OPS-04`: "events ingested, parse failures, EDDN lag, queue
depth" - and closes the note in `api/html/health.py` that deferred queue
depth and the parse-failure rate to a later phase.

**No `prometheus_client`, and the reason is structural rather than
preference** (`D-38`). That library's model is in-process counters scraped
per process, and this deployment cannot use it: Caddy is the only container
that publishes a port (`NFR-OPS-05`), so a scraper can reach `web` and
nothing else. The numbers `NFR-OPS-04` asks for are produced by the other two
processes - `eddn` counts messages, the worker drains the queue - so they have
to come from the state those processes already share, which is Redis and
Postgres. An in-process registry in `web` would faithfully report that `web`
has ingested nothing.

So this reads the counters that already exist (`edbgs.eddn.status` has kept
them since Phase 4, the arq queue is a Redis sorted set, the ingest totals are
columns) and renders the text exposition format, which is a dozen lines of
string formatting. The alternative - a dependency plus a Redis-backed
multiprocess collector - would be more moving parts for the same output.

**Counter honesty.** Prometheus counters are supposed to increase for the
life of a process. These are read from durable state instead, which is better
behaved in one way - they survive a restart - and worse in another:
invalidating a `journal_file` (`FR-ING-16`) removes its row and the totals
step *down*. Prometheus handles a counter reset by design, so the effect is a
gap rather than a wrong rate, and the alternative would be keeping a second
set of numbers that disagreed with the database. Noted in the HELP text,
where whoever is reading a graph will see it.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field

from redis.asyncio import Redis
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.eddn import status as eddn_status
from edbgs.models.enums import JournalFileStatus
from edbgs.models.ingest import JournalFile
from edbgs.worker.jobs import read_heartbeat_age_seconds

logger = logging.getLogger(__name__)

# arq's default queue is a Redis sorted set, so depth is its cardinality.
# Named here rather than imported from `arq.constants` so a library rename
# shows up as a failing test instead of a metric that silently reads zero.
ARQ_QUEUE_KEY = "arq:queue"

METRIC_PREFIX = "edbgs_"


@dataclass
class Snapshot:
    """Every number one scrape reports.

    `None` means "could not be read", which is rendered as the metric being
    *absent* rather than as zero. A queue depth of 0 and an unreachable Redis
    are different facts, and an alert built on the second being reported as
    the first would fire never.
    """

    events_ingested: int | None = None
    events_unknown: int | None = None
    events_duplicate: int | None = None
    malformed_lines: int | None = None
    files_by_status: dict[str, int] = field(default_factory=dict)
    eddn_last_message_age_seconds: float | None = None
    eddn_counters: dict[str, int] = field(default_factory=dict)
    queue_depth: int | None = None
    worker_heartbeat_age_seconds: float | None = None


def _escape(value: str) -> str:
    """Escape a label value per the exposition format."""
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _number(value: float) -> str:
    """Render a sample value without losing any of it.

    Not `%g`, which defaults to six significant figures: an
    `events_ingested_total` of 1,234,567 would come out as `1.23457e+06`, and
    Prometheus would accept it quite happily. The counter would then be
    *rounded*, so every `rate()` computed over it would be wrong by whatever
    the rounding discarded - a quiet, plausible error, which is the worst kind
    to have in a metric.

    Integral values render as integers, because counters are counts and
    `1e+06` is nobody's idea of a readable total; anything else uses `repr`,
    the shortest text that round-trips the float exactly.
    """
    if value == int(value) and abs(value) < 2**53:
        return str(int(value))
    return repr(float(value))


def _render(
    lines: list[str],
    name: str,
    kind: str,
    help_text: str,
    value: float | None = None,
    *,
    labelled: dict[str, float] | None = None,
    label: str = "",
) -> None:
    """Append one metric family, or nothing at all when it is unreadable."""
    if value is None and not labelled:
        return
    full = f"{METRIC_PREFIX}{name}"
    lines.append(f"# HELP {full} {help_text}")
    lines.append(f"# TYPE {full} {kind}")
    if labelled:
        for key, each in sorted(labelled.items()):
            lines.append(f'{full}{{{label}="{_escape(key)}"}} {_number(each)}')
    elif value is not None:
        lines.append(f"{full} {_number(value)}")


def render(snapshot: Snapshot) -> str:
    """The text exposition format for one snapshot."""
    lines: list[str] = []

    _render(
        lines,
        "events_ingested_total",
        "counter",
        (
            "Journal events stored. Read from journal_file, so invalidating a "
            "file steps this down - Prometheus reads that as a counter reset."
        ),
        snapshot.events_ingested,
    )
    _render(
        lines,
        "events_unknown_total",
        "counter",
        "Events whose name the parser does not know. Counted, never fatal (FR-ING-13).",
        snapshot.events_unknown,
    )
    _render(
        lines,
        "events_duplicate_total",
        "counter",
        "Events already stored when seen again. Expected, not a fault (FR-ING-08).",
        snapshot.events_duplicate,
    )
    _render(
        lines,
        "parse_failures_total",
        "counter",
        (
            "Journal lines that could not be parsed. The parse-failure signal "
            "NFR-OPS-04 asks for; a file continues past one (FR-ING-13)."
        ),
        snapshot.malformed_lines,
    )
    _render(
        lines,
        "journal_files_total",
        "counter",
        "Uploaded and plugin-submitted files, by outcome.",
        labelled={k: float(v) for k, v in snapshot.files_by_status.items()},
        label="status",
    )
    _render(
        lines,
        "eddn_last_message_age_seconds",
        "gauge",
        (
            "Seconds since the subscriber last had a message. Absent before "
            "its first one - starting up is not the same as stalled (D-24)."
        ),
        snapshot.eddn_last_message_age_seconds,
    )
    _render(
        lines,
        "eddn_messages_total",
        "counter",
        "EDDN messages by outcome, including the ones filtered and dropped.",
        labelled={k: float(v) for k, v in snapshot.eddn_counters.items()},
        label="reason",
    )
    _render(
        lines,
        "worker_queue_depth",
        "gauge",
        "Jobs waiting in the arq queue. The queue-depth signal NFR-OPS-06 alerts on.",
        snapshot.queue_depth,
    )
    _render(
        lines,
        "worker_heartbeat_age_seconds",
        "gauge",
        "Seconds since the worker last wrote its heartbeat. Absent if it never has.",
        snapshot.worker_heartbeat_age_seconds,
    )

    return "\n".join(lines) + "\n" if lines else ""


@dataclass(frozen=True, slots=True)
class _DbMetrics:
    """What one database read yields. A dataclass rather than a dict so the
    fields are typed at the point of use instead of cast there."""

    events_ingested: int
    events_unknown: int
    events_duplicate: int
    malformed_lines: int
    files_by_status: dict[str, int]


@dataclass(frozen=True, slots=True)
class _RedisMetrics:
    eddn_age: float | None
    eddn_counters: dict[str, int]
    queue_depth: int
    heartbeat_age: float | None


async def _ingest_totals(session: AsyncSession) -> _DbMetrics:
    """Sums over `journal_file`, plus the per-line failures from job progress.

    `journal_file` is small - one row per upload - so summing it beats
    counting `raw_event`, which is partitioned and runs to hundreds of
    thousands of rows. A scrape must not be the most expensive query the
    deployment runs.
    """
    totals = (
        await session.execute(
            select(
                func.coalesce(func.sum(JournalFile.events_stored), 0),
                func.coalesce(func.sum(JournalFile.events_unknown), 0),
                func.coalesce(func.sum(JournalFile.events_duplicate), 0),
            )
        )
    ).one()

    by_status = {
        str(status): int(count)
        for status, count in (
            await session.execute(
                select(JournalFile.status, func.count()).group_by(JournalFile.status)
            )
        ).all()
    }
    # Every status present, so a graph of `rejected` does not vanish when
    # nothing has been rejected yet.
    for status in JournalFileStatus:
        by_status.setdefault(status.value, 0)

    # Per-line parse failures live in `ingest_job.progress->'per_file'`, not in
    # a column: `FileResult.malformed_lines` is reported to the uploader and
    # kept in the job record. Summing the JSONB is the only way to total them,
    # and `ingest_job` is small enough for that to be fine.
    malformed = (
        await session.execute(
            text(
                "SELECT coalesce(sum((entry->>'malformed_lines')::bigint), 0) "
                "FROM ingest_job, "
                "jsonb_array_elements(coalesce(progress->'per_file', '[]'::jsonb)) entry"
            )
        )
    ).scalar_one()

    return _DbMetrics(
        events_ingested=int(totals[0]),
        events_unknown=int(totals[1]),
        events_duplicate=int(totals[2]),
        malformed_lines=int(malformed),
        files_by_status=by_status,
    )


async def _redis_metrics(redis: Redis) -> _RedisMetrics:
    eddn = await eddn_status.read_status(redis)
    return _RedisMetrics(
        eddn_age=eddn.last_message_age_seconds,
        eddn_counters=dict(eddn.counters),
        queue_depth=int(await redis.zcard(ARQ_QUEUE_KEY)),
        heartbeat_age=await read_heartbeat_age_seconds(redis),
    )


async def collect(session: AsyncSession, redis: Redis) -> Snapshot:
    """Read every metric, letting either source fail without the other.

    Redis and Postgres are read independently and a failure in one leaves the
    other's metrics intact: a scrape that reports nothing because one
    subsystem is down is a scrape that cannot tell you which.
    """
    snapshot = Snapshot()

    db_result, redis_result = await asyncio.gather(
        _ingest_totals(session), _redis_metrics(redis), return_exceptions=True
    )

    if isinstance(db_result, _DbMetrics):
        snapshot.events_ingested = db_result.events_ingested
        snapshot.events_unknown = db_result.events_unknown
        snapshot.events_duplicate = db_result.events_duplicate
        snapshot.malformed_lines = db_result.malformed_lines
        snapshot.files_by_status = db_result.files_by_status
    elif isinstance(db_result, BaseException):
        logger.warning("metrics.database_unreadable", exc_info=db_result)

    if isinstance(redis_result, _RedisMetrics):
        snapshot.eddn_last_message_age_seconds = redis_result.eddn_age
        snapshot.eddn_counters = redis_result.eddn_counters
        snapshot.queue_depth = redis_result.queue_depth
        snapshot.worker_heartbeat_age_seconds = redis_result.heartbeat_age
    elif isinstance(redis_result, BaseException):
        logger.warning("metrics.redis_unreadable", exc_info=redis_result)

    return snapshot
