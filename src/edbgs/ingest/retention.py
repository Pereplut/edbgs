"""Raw-event retention purge by partition drop.

Implements FR-ING-12 and the recorded-boundary half of FR-ING-14.

`raw_event` is range-partitioned by month (`edbgs.ingest.partitions`), so
purging is `DROP TABLE` on whole partitions rather than a delete of hundreds
of millions of rows. That choice decides the shape of everything here:

- **A partition is dropped only when every row it could hold is past the
  cutoff.** Its range is half-open `[start, end)`, so the test is
  `end <= cutoff`. A partition straddling the cutoff is kept whole. Trimming
  it would mean deleting rows inside a partition, which is the operation the
  partitioning exists to avoid.
- **The boundary is therefore not the cutoff.** It is the start of the oldest
  partition still standing, which is usually earlier than `now - N days` and
  never later. Recording the cutoff instead would claim we no longer hold raw
  events that we do, and `FR-ING-14` reads this number to decide what can be
  reprocessed - so overstating it would mark reprocessable periods as dead.
- **Nothing is retained forever by accident.** Derived rows are forever
  (`OQ-06`, `AS-06`); this bounds only how far back a reparse can reach.

The purge is idempotent: a second run finds nothing droppable and records a
row saying so, because "we ran and there was nothing to do" is the normal
case and is worth distinguishing from "we never ran".
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.ingest.partitions import PARENT_TABLE, list_partitions, month_bounds
from edbgs.models.ingest import RetentionPurge

logger = logging.getLogger(__name__)

# `raw_event_YYYY_MM`, as `partitions.partition_name` builds it. Anything in
# `pg_inherits` that does not match is not ours to drop - a manually attached
# archive partition, say - and is left alone rather than guessed at.
_PARTITION_NAME = re.compile(rf"^{re.escape(PARENT_TABLE)}_(\d{{4}})_(\d{{2}})$")


@dataclass(frozen=True)
class PurgeOutcome:
    """What a purge did, whether or not it dropped anything."""

    boundary: datetime
    partitions_dropped: list[str]
    rows_dropped: int
    retention_days: int

    @property
    def dropped_anything(self) -> bool:
        return bool(self.partitions_dropped)


def partition_start(name: str) -> datetime | None:
    """The UTC month a partition name covers, or None if it is not ours."""
    match = _PARTITION_NAME.match(name)
    if match is None:
        return None
    year, month = int(match.group(1)), int(match.group(2))
    if not 1 <= month <= 12:  # pragma: no cover - unreachable via \d{2} + range
        return None
    return datetime(year, month, 1, tzinfo=UTC)


def cutoff_for(retention_days: int, *, now: datetime) -> datetime:
    """The instant before which raw events are eligible for dropping.

    A naive `now` is refused rather than coerced. `astimezone` would read it
    as *local* time, which on a host west of UTC shifts the cutoff later and
    could drop a partition early - and dropping a partition early is not
    recoverable (domain rule 2).
    """
    if now.tzinfo is None:
        raise TypeError("`now` must be timezone-aware; a naive datetime would be read as local")
    return now.astimezone(UTC) - timedelta(days=retention_days)


def plan_purge(
    partitions: list[str], *, retention_days: int, now: datetime
) -> tuple[list[str], datetime]:
    """Decide which partitions to drop, and the boundary that leaves.

    Pure, so the rule is testable without a database - which matters because
    the rule is the part that is easy to get subtly wrong and impossible to
    undo.
    """
    cutoff = cutoff_for(retention_days, now=now)

    dated = sorted(
        (start, name)
        for name, start in ((name, partition_start(name)) for name in partitions)
        if start is not None
    )

    droppable: list[str] = []
    retained: list[datetime] = []
    for start, name in dated:
        _, end = month_bounds(start)
        if end <= cutoff:
            droppable.append(name)
        else:
            retained.append(start)

    # With nothing retained, the boundary is the cutoff: we hold no raw events
    # at all, so claiming an earlier boundary would understate the loss.
    boundary = retained[0] if retained else cutoff
    return droppable, boundary


async def count_rows(session: AsyncSession, partition: str) -> int:
    """Rows in one partition, counted before it is dropped.

    Worth the scan: it is the only chance to say how much was discarded, and
    the number goes in the audit row. Identifier comes from
    `_PARTITION_NAME`, never from user input.
    """
    # Interpolated, not bound: an identifier cannot be a bind parameter. Safe
    # because `partition` reached here only by matching `_PARTITION_NAME`, so
    # it is `raw_event_YYYY_MM` and nothing else - never user input.
    result = await session.execute(text(f'SELECT count(*) FROM "{partition}"'))
    return int(result.scalar_one())


async def current_boundary(session: AsyncSession) -> datetime | None:
    """The newest recorded purge boundary, or None if nothing was ever purged.

    None means every raw event we ever stored is still stored, so nothing is
    out of reprocessing reach - which is not the same as a boundary at the
    beginning of time, and callers must not conflate them.
    """
    result = await session.execute(
        select(RetentionPurge.boundary).order_by(RetentionPurge.boundary.desc()).limit(1)
    )
    return result.scalars().first()


async def purge_raw_events(
    session: AsyncSession,
    *,
    retention_days: int,
    now: datetime | None = None,
    executed_by: int | None = None,
    dry_run: bool = False,
) -> PurgeOutcome:
    """Drop every partition entirely older than the cutoff and record it.

    `dry_run` plans and counts without dropping or recording, so an operator
    can see what a purge would destroy before it destroys it. The partitioned
    parent is never touched; only its children are dropped.
    """
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    existing = await list_partitions(session)
    droppable, boundary = plan_purge(existing, retention_days=retention_days, now=moment)

    rows = 0
    for name in droppable:
        rows += await count_rows(session, name)

    outcome = PurgeOutcome(
        boundary=boundary,
        partitions_dropped=droppable,
        rows_dropped=rows,
        retention_days=retention_days,
    )

    if dry_run:
        logger.info(
            "retention.purge_dry_run",
            extra={
                "partitions": droppable,
                "rows": rows,
                "boundary": boundary.isoformat(),
            },
        )
        return outcome

    for name in droppable:
        # DDL takes no bind parameters; `name` came from `_PARTITION_NAME`.
        await session.execute(text(f'DROP TABLE IF EXISTS "{name}"'))

    session.add(
        RetentionPurge(
            executed_at=moment,
            executed_by=executed_by,
            retention_days=retention_days,
            boundary=boundary,
            partitions_dropped=droppable,
            rows_dropped=rows,
        )
    )
    await session.commit()

    logger.info(
        "retention.purged",
        extra={
            "partitions": droppable,
            "rows": rows,
            "boundary": boundary.isoformat(),
            "retention_days": retention_days,
        },
    )
    return outcome
