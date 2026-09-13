"""Location context resolution — "the critical part".

Implements FR-ING-09/10, NFR-PRIV-02 and `AS-03`, and CLAUDE.md domain
rule 4: "Location context is resolved from `cmdr_location_history` by
timestamp, never from 'the current system' of the parse loop."

That rule is the whole design. Most BGS-relevant events carry no system —
`Bounty`, `RedeemVoucher`, `MissionCompleted`, `MarketSell`, `PayFines` — so
the system has to be inferred from where the commander was at that instant.
A parse loop that tracks "the current system" as it reads gets this right
only while files are read in order, and files are not read in order:
uploads arrive weeks late, out of sequence, and overlapping (`FR-ING-09`).

Resolving from a persisted per-CMDR timeline instead makes the answer a
property of the data rather than of the reading order, which is what makes
"uploading the two files in reverse order produces byte-identical derived
rows" (06-PLAN.md Phase 2) true rather than hopeful.

Timeline rows are written for **every** position event, including
unmonitored systems, because a jump through an unmonitored system determines
the context of everything after it. They carry four columns and no payload
(`NFR-PRIV-02`).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.ingest.whitelist import IDENTITY_EVENTS
from edbgs.models.ingest import CmdrLocationHistory, RawEvent

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class LocationFix:
    """Where a commander was at a given moment."""

    at: datetime
    system_address: int | None
    market_id: int | None


@dataclass(slots=True)
class TimelineWriter:
    """Buffers timeline rows for one file, then writes them in one statement.

    Buffered because a single journal produces thousands of position events
    and a round trip each would dominate the parse budget (`NFR-PERF-02`:
    a 4 MB file in under 10 s).
    """

    cmdr_id: int
    rows: dict[datetime, LocationFix]

    @classmethod
    def for_cmdr(cls, cmdr_id: int) -> TimelineWriter:
        return cls(cmdr_id=cmdr_id, rows={})

    def record(self, at: datetime, system_address: int | None, market_id: int | None) -> None:
        """Note a position. Later writes for the same instant win.

        `Docked` and `Location` can share a timestamp, and the one carrying a
        `MarketID` is the more specific answer; taking the last write keeps
        the station rather than dropping it.
        """
        existing = self.rows.get(at)
        if existing is not None:
            if system_address is None:
                system_address = existing.system_address
            if market_id is None:
                market_id = existing.market_id
        self.rows[at] = LocationFix(at=at, system_address=system_address, market_id=market_id)

    async def flush(self, session: AsyncSession) -> int:
        """Insert the buffered rows, ignoring ones already present.

        `ON CONFLICT DO NOTHING` on the `(cmdr_id, at)` primary key: a
        re-uploaded file rewrites the same timeline, and that must be a
        no-op rather than an error (`FR-ING-08`).
        """
        if not self.rows:
            return 0

        payload = [
            {
                "cmdr_id": self.cmdr_id,
                "at": fix.at,
                "system_address": fix.system_address,
                "market_id": fix.market_id,
            }
            for fix in self.rows.values()
        ]
        statement = pg_insert(CmdrLocationHistory).values(payload)
        await session.execute(
            statement.on_conflict_do_nothing(index_elements=["cmdr_id", "at"])
        )
        written = len(payload)
        self.rows.clear()
        return written


async def resolve_at(
    session: AsyncSession, cmdr_id: int, moment: datetime
) -> LocationFix | None:
    """The commander's position at `moment`: greatest `at <= moment`.

    Returns None when no timeline row precedes the event — a first upload
    that starts mid-session. The caller stores the event with
    `system_address = NULL` and `context_resolved = false`, and a later
    backfill re-resolves it (03-ARCHITECTURE.md Stage 3).
    """
    statement = (
        select(
            CmdrLocationHistory.at,
            CmdrLocationHistory.system_address,
            CmdrLocationHistory.market_id,
        )
        .where(CmdrLocationHistory.cmdr_id == cmdr_id, CmdrLocationHistory.at <= moment)
        .order_by(CmdrLocationHistory.at.desc())
        .limit(1)
    )
    row = (await session.execute(statement)).first()
    if row is None:
        return None
    return LocationFix(at=row[0], system_address=row[1], market_id=row[2])


class ContextResolver:
    """Resolves many events against one commander's timeline.

    Loads the timeline once per file rather than issuing a query per event.
    A journal is a few hours of one commander's play, so the slice needed is
    small even when the table is not.
    """

    def __init__(self, cmdr_id: int, fixes: list[LocationFix]) -> None:
        self.cmdr_id = cmdr_id
        # Ascending by `at`, so a reverse scan finds the latest preceding fix.
        self._fixes = sorted(fixes, key=lambda fix: fix.at)

    @classmethod
    async def load(
        cls, session: AsyncSession, cmdr_id: int, since: datetime, until: datetime
    ) -> ContextResolver:
        """Load the timeline covering `[since, until]`, plus the fix before it.

        The preceding fix matters: an event at the very start of a file is
        placed by where the commander already was, which is a row written by
        an earlier file.
        """
        window = (
            select(
                CmdrLocationHistory.at,
                CmdrLocationHistory.system_address,
                CmdrLocationHistory.market_id,
            )
            .where(
                CmdrLocationHistory.cmdr_id == cmdr_id,
                CmdrLocationHistory.at >= since,
                CmdrLocationHistory.at <= until,
            )
            .order_by(CmdrLocationHistory.at)
        )
        fixes = [
            LocationFix(at=row[0], system_address=row[1], market_id=row[2])
            for row in (await session.execute(window))
        ]

        preceding = await resolve_at(session, cmdr_id, since)
        if preceding is not None:
            fixes.append(preceding)
        return cls(cmdr_id, fixes)

    def add(self, fix: LocationFix) -> None:
        """Add a fix produced by the file currently being parsed."""
        self._fixes.append(fix)
        self._fixes.sort(key=lambda item: item.at)

    def at(self, moment: datetime) -> LocationFix | None:
        """The latest fix at or before `moment`, or None."""
        found: LocationFix | None = None
        for fix in self._fixes:
            if fix.at > moment:
                break
            found = fix
        return found


async def backfill_unresolved(
    session: AsyncSession, cmdr_id: int, monitored: set[int], *, limit: int = 5000
) -> tuple[int, int]:
    """Place stored events that had no context when they arrived.

    The second half of Stage 3: "If no timeline row precedes an event ... a
    later backfill pass re-resolves it." Runs after every ingest for the
    commander concerned, so a file uploaded out of order places the events an
    earlier upload could not — which is what makes reverse-order uploads
    converge (`FR-ING-09`).

    It also applies the **deferred monitoring filter**. An unplaceable event
    is stored rather than dropped, because the file that says where the
    commander was may not have arrived yet; once it can be placed, an event
    outside the monitored set is deleted here instead. Without this, storing
    unplaceable events would quietly become a way around `FR-ING-10`.

    Returns `(placed, removed)`.
    """
    statement = (
        select(RawEvent.id, RawEvent.timestamp)
        .where(
            RawEvent.cmdr_id == cmdr_id,
            RawEvent.context_resolved.is_(False),
            RawEvent.is_invalid.is_(False),
            RawEvent.event.not_in(sorted(IDENTITY_EVENTS)),
        )
        .order_by(RawEvent.timestamp)
        .limit(limit)
    )
    pending = list(await session.execute(statement))
    if not pending:
        return 0, 0

    placed = removed = 0
    for event_id, moment in pending:
        fix = await resolve_at(session, cmdr_id, moment)
        if fix is None or fix.system_address is None:
            # Still unplaceable. Left alone: the file that would place it may
            # yet be uploaded.
            continue

        if fix.system_address not in monitored:
            await session.execute(
                delete(RawEvent).where(
                    RawEvent.id == event_id, RawEvent.timestamp == moment
                )
            )
            removed += 1
            continue

        await session.execute(
            update(RawEvent)
            .where(RawEvent.id == event_id, RawEvent.timestamp == moment)
            .values(
                system_address=fix.system_address,
                market_id=fix.market_id,
                context_resolved=True,
            )
        )
        placed += 1

    if placed or removed:
        logger.info(
            "ingest.context_backfilled",
            extra={"cmdr_id": cmdr_id, "placed": placed, "removed": removed},
        )
    return placed, removed
