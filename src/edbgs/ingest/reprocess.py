"""Rebuilding derived rows from retained raw events.

Implements FR-ING-14. 03-ARCHITECTURE.md "Invalidation" states the division
of labour this rests on:

> Reprocessing rebuilds derived rows *from the same raw events*, so it cannot
> undo data that should never have entered.

So this is not a repair tool. It answers one question - "the parser changed;
what would it have produced from what we kept?" - and nothing else. Removing
data that should never have arrived is invalidation's job (`FR-ING-16`,
domain rule 12), and the two must not be confused: a reprocess over bad
input faithfully rebuilds the same bad rows.

**The unit is a calendar month**, because that is the unit the retention
purge works in (`edbgs.ingest.retention`). A period whose partition has been
dropped cannot be reprocessed at all, and lining the two up means
"reprocessable" is a property of a period rather than a surprise discovered
halfway through a job.

**Scope: journal-sourced raw events.** EDDN rows have their own derivation
path with its own conflict handling (`edbgs.ingest.eddn_ingest`), so
replaying them through the journal's Stage 6 would be a different
computation wearing the same name. EDSM-backfilled presences carry no
`raw_event_id` at all and so are untouched by construction - which is the
behaviour we want: a reprocess must not delete an observation it has no
source to rebuild.

**Stages 1-5 are not re-run.** They already happened and their results are
on the row: the payload is stored stripped (`NFR-PRIV-01`), and
`system_address` / `market_id` hold whatever the context resolver settled at
the time. Re-resolving against today's longer timeline would change a row's
context depending on what has been uploaded since, which is precisely the
order-dependence `FR-ING-09` exists to prevent.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.ingest import derive
from edbgs.ingest.derive import FactionCache
from edbgs.ingest.events import parse_event
from edbgs.ingest.partitions import month_bounds
from edbgs.ingest.pipeline import FileResult, derive_stored_event
from edbgs.ingest.retention import current_boundary
from edbgs.models.bgs import Activity
from edbgs.models.enums import JournalFileStatus, ObservationSource
from edbgs.models.galaxy import PresenceObservation
from edbgs.models.identity import Cmdr
from edbgs.models.ingest import JournalFile, RawEvent

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Period:
    """One reprocessable month, and whether it actually is."""

    month: datetime
    raw_events: int
    reprocessable: bool
    # Set when `reprocessable` is false, so a UI can say why rather than
    # just greying a button out.
    reason: str | None = None


@dataclass(slots=True)
class ReprocessOutcome:
    """What a reprocess rebuilt, or why it did not run."""

    month: datetime
    refused: str | None = None
    raw_events_read: int = 0
    activities_deleted: int = 0
    presences_deleted: int = 0
    activities_written: int = 0
    presences_written: int = 0
    missions_touched: int = 0
    # 0 until a run sets it. Not `= PARSER_VERSION`: a module-level default
    # is bound at import, so it would report the version the process started
    # with rather than the one the rebuild actually stamped - which is the
    # single number this whole operation exists to change.
    parser_version: int = 0
    malformed: int = 0
    unknown: dict[str, int] = field(default_factory=dict)

    @property
    def ran(self) -> bool:
        return self.refused is None


async def periods(session: AsyncSession) -> list[Period]:
    """Every month holding journal raw events, newest first.

    A month at or after the purge boundary is reprocessable; one before it is
    not, because its partition is gone. `current_boundary()` returning None
    means nothing was ever purged, so every period is reachable - which is
    not the same as a boundary at the beginning of time and is why the None
    is handled explicitly rather than defaulted.
    """
    boundary = await current_boundary(session)

    # Grouped by the expression itself, not by its label: Postgres will not
    # resolve a label in `GROUP BY` when the select list binds parameters,
    # and the failure is a hard error rather than a wrong answer.
    month_of = func.date_trunc("month", RawEvent.timestamp)
    rows = (
        await session.execute(
            select(month_of.label("month"), func.count().label("total"))
            .where(
                RawEvent.source == ObservationSource.journal,
                RawEvent.is_invalid.is_(False),
            )
            .group_by(month_of)
            .order_by(month_of.desc())
        )
    ).all()

    found: list[Period] = []
    for month, total in rows:
        moment = month if month.tzinfo is not None else month.replace(tzinfo=UTC)
        if boundary is not None and moment < boundary:
            found.append(
                Period(
                    month=moment,
                    raw_events=int(total),
                    reprocessable=False,
                    reason=(
                        "raw events for this period were purged on "
                        f"{boundary:%Y-%m-%d}; derived rows remain but cannot be rebuilt"
                    ),
                )
            )
        else:
            found.append(
                Period(month=moment, raw_events=int(total), reprocessable=True)
            )
    return found


async def reprocess_month(
    session: AsyncSession, *, month: datetime, actor_user_id: int | None = None
) -> ReprocessOutcome:
    """Delete and rebuild the derived rows for one month.

    Refused rather than partially applied when the period is behind the purge
    boundary: deleting rows we cannot rebuild would turn a parser improvement
    into silent data loss, which is the one outcome worse than stale derived
    rows.
    """
    start, end = month_bounds(month)
    outcome = ReprocessOutcome(month=start)

    boundary = await current_boundary(session)
    if boundary is not None and start < boundary:
        outcome.refused = (
            f"raw events before {boundary:%Y-%m-%d} were purged; "
            f"{start:%Y-%m} cannot be rebuilt"
        )
        logger.warning(
            "reprocess.refused",
            extra={"month": start.isoformat(), "boundary": boundary.isoformat()},
        )
        return outcome

    stored = (
        (
            await session.execute(
                select(RawEvent)
                .where(
                    RawEvent.timestamp >= start,
                    RawEvent.timestamp < end,
                    RawEvent.source == ObservationSource.journal,
                    RawEvent.is_invalid.is_(False),
                )
                # Timestamp order, then id: derivation is order-sensitive for
                # missions, where an accept must be seen before the
                # completion that resolves it.
                .order_by(RawEvent.timestamp, RawEvent.id)
            )
        )
        .scalars()
        .all()
    )
    outcome.raw_events_read = len(stored)
    if not stored:
        return outcome

    raw_ids = [row.id for row in stored]
    file_ids = sorted({row.journal_file_id for row in stored if row.journal_file_id is not None})

    # The two derived tables carry provenance differently, and this follows
    # each one rather than imposing a single scheme on both.
    #
    # `Activity` stamps `raw_event_id` on every row, so the delete is exact:
    # precisely the rows these events produced, and nothing else.
    outcome.activities_deleted = int(
        (
            await session.execute(
                select(func.count()).where(Activity.raw_event_id.in_(raw_ids))
            )
        ).scalar_one()
    )
    await session.execute(delete(Activity).where(Activity.raw_event_id.in_(raw_ids)))

    # `PresenceObservation` deliberately leaves `raw_event_id` null - its
    # model says so, and invalidation acts on `journal_file_id` for the same
    # reason: one position event writes a row per faction, so a presence has
    # no single originating event to point at. The delete therefore scopes by
    # file *and* by `observed_at` inside the month, because a file can
    # straddle a month boundary and deleting by file alone would remove rows
    # outside the period being rebuilt. EDDN and EDSM presences carry no
    # `journal_file_id`, so they are excluded by construction - which matters:
    # a reprocess must not delete an observation it has no source to rebuild.
    presence_scope = (
        PresenceObservation.journal_file_id.in_(file_ids),
        PresenceObservation.observed_at >= start,
        PresenceObservation.observed_at < end,
    )
    outcome.presences_deleted = int(
        (await session.execute(select(func.count()).where(*presence_scope))).scalar_one()
    )
    await session.execute(delete(PresenceObservation).where(*presence_scope))

    factions = FactionCache()
    # A `FileResult` is the counter bag Stage 6 writes into. Reprocessing is
    # not a file, so one throwaway instance collects the whole month's counts
    # and only the parts that mean anything here are reported.
    result = FileResult(
        filename=f"reprocess:{start:%Y-%m}", status=JournalFileStatus.done
    )

    cmdrs: dict[int, Cmdr] = {}
    files: dict[int, JournalFile] = {}

    for row in stored:
        try:
            event = parse_event(dict(row.payload))
        except ValueError:
            # A stored payload that no longer parses is a parser regression,
            # not a corrupt row: it was accepted by an earlier version. Count
            # it and keep going (`FR-ING-13`), because aborting the month
            # would leave the derived rows deleted.
            outcome.malformed += 1
            logger.warning(
                "reprocess.unparseable_payload",
                extra={"raw_event_id": row.id, "event": row.event},
            )
            continue

        cmdr = await _load_cmdr(session, cmdrs, row.cmdr_id)
        journal_file = await _load_file(session, files, row.journal_file_id)
        if cmdr is None or journal_file is None:
            # Both are SET NULL on delete, so a purged commander leaves rows
            # with nothing to attribute to. Skipped rather than guessed.
            outcome.unknown[row.event] = outcome.unknown.get(row.event, 0) + 1
            continue

        await derive_stored_event(
            session,
            event=event,
            payload=dict(row.payload),
            cmdr=cmdr,
            journal_file=journal_file,
            game_version=row.game_version or "",
            system_address=row.system_address,
            market_id=row.market_id,
            factions=factions,
            raw_event_id=row.id,
            result=result,
        )

    outcome.parser_version = derive.PARSER_VERSION
    outcome.activities_written = result.activities_written
    outcome.presences_written = result.presences_written
    outcome.missions_touched = result.missions_touched
    outcome.malformed += result.malformed_lines

    await session.commit()

    logger.info(
        "reprocess.completed",
        extra={
            "month": start.isoformat(),
            "raw_events": outcome.raw_events_read,
            "activities_deleted": outcome.activities_deleted,
            "activities_written": outcome.activities_written,
            "presences_deleted": outcome.presences_deleted,
            "presences_written": outcome.presences_written,
            "parser_version": derive.PARSER_VERSION,
            "actor_user_id": actor_user_id,
        },
    )
    return outcome


async def _load_cmdr(
    session: AsyncSession, cache: dict[int, Cmdr], cmdr_id: int | None
) -> Cmdr | None:
    if cmdr_id is None:
        return None
    if cmdr_id not in cache:
        found = await session.get(Cmdr, cmdr_id)
        if found is None:
            return None
        cache[cmdr_id] = found
    return cache[cmdr_id]


async def _load_file(
    session: AsyncSession, cache: dict[int, JournalFile], file_id: int | None
) -> JournalFile | None:
    if file_id is None:
        return None
    if file_id not in cache:
        found = await session.get(JournalFile, file_id)
        if found is None:
            return None
        cache[file_id] = found
    return cache[file_id]
