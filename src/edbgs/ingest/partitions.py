"""Monthly partition management for `raw_event`.

`raw_event` is partitioned by range on `timestamp` so the retention purge is
a `DROP TABLE` rather than a mass delete (`FR-ING-12`, 04-DATA-MODEL.md).
There is no `DEFAULT` partition — a row whose month has no partition must
fail at insert rather than accumulate somewhere undroppable — so a partition
has to exist before anything is written into it.

Journals arrive out of order and can be months old (`FR-ING-09`), so the
months needed are a property of the *file*, not of the wall clock. The
pipeline asks for the months its events span before it inserts any of them.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

PARENT_TABLE = "raw_event"


def month_bounds(moment: datetime) -> tuple[datetime, datetime]:
    """The half-open `[start, end)` UTC month containing `moment`."""
    if moment.tzinfo is None:  # pragma: no cover - callers pass aware datetimes
        moment = moment.replace(tzinfo=UTC)
    moment = moment.astimezone(UTC)
    start = moment.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = (
        start.replace(year=start.year + 1, month=1)
        if start.month == 12
        else start.replace(month=start.month + 1)
    )
    return start, end


def partition_name(moment: datetime) -> str:
    start, _ = month_bounds(moment)
    return f"{PARENT_TABLE}_{start:%Y_%m}"


async def ensure_partition(session: AsyncSession, moment: datetime) -> str:
    """Create the monthly partition covering `moment` if it is missing.

    `IF NOT EXISTS` rather than a check-then-create: two workers ingesting
    files from the same month at the same time would otherwise race, and the
    loser would fail a whole job over a partition the winner had just made.
    """
    start, end = month_bounds(moment)
    name = partition_name(moment)

    # Identifiers are derived from a datetime, not from user input, so they
    # cannot carry an injection; bind parameters are not accepted in DDL.
    await session.execute(
        text(
            f'CREATE TABLE IF NOT EXISTS "{name}" PARTITION OF "{PARENT_TABLE}" '
            f"FOR VALUES FROM ('{start.isoformat()}') TO ('{end.isoformat()}')"
        )
    )
    return name


async def ensure_partitions_for(session: AsyncSession, moments: list[datetime]) -> set[str]:
    """Create every monthly partition the given timestamps need."""
    created: set[str] = set()
    for start in sorted({month_bounds(moment)[0] for moment in moments}):
        created.add(await ensure_partition(session, start))
    if created:
        logger.debug("raw_event.partitions_ensured", extra={"partitions": sorted(created)})
    return created


async def list_partitions(session: AsyncSession) -> list[str]:
    """Existing partitions of `raw_event`, oldest first. Used by tests and ops."""
    result = await session.execute(
        text(
            "SELECT c.relname FROM pg_inherits i "
            "JOIN pg_class c ON c.oid = i.inhrelid "
            "JOIN pg_class p ON p.oid = i.inhparent "
            "WHERE p.relname = :parent ORDER BY c.relname"
        ),
        {"parent": PARENT_TABLE},
    )
    return [str(row[0]) for row in result]
