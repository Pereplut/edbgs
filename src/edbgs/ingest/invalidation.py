"""Invalidating a source, and the removal of what it produced.

Implements FR-ING-16 and `D-15`, `AS-14`. 03-ARCHITECTURE.md "Invalidation"
explains why this exists at all:

> Reprocessing rebuilds derived rows *from the same raw events*, so it cannot
> undo data that should never have entered ... Editing records directly is
> worse — it destroys provenance and makes every later number unauditable.

CLAUDE.md domain rule 12 states it as a rule: bad data is removed by
invalidating its source file or batch, never by editing or deleting derived
rows in place.

The operation, per the spec's numbered sequence:

1. the `journal_file` row is stamped with actor, time and reason — and kept;
2. its `raw_event` rows are marked invalid, never deleted (`AS-14`), so the
   record of what was removed survives;
3. derived rows tracing to it are deleted;
4. re-uploading the same file must not resurrect the data.

Step 4 is the one that is easy to get wrong. Marking the raw events invalid
is not enough on its own: their dedup hashes still occupy the unique index,
so a re-upload is refused as a duplicate and stores nothing — which is
exactly the required behaviour, and is why invalidation deliberately does
*not* delete them.

Steps 3-5 were partly deferred when this was written: `activity` did not
exist until Phase 5 and `attribution` until Phase 6, so only presences were
deleted and no tick was re-rolled. Both tables arrived and this was not
revisited, which left invalidating a file deleting its presences while its
bounties, bonds and mission rows stayed in attribution - `FR-ING-16` says
"derived rows tracing to it are removed and affected ticks re-rolled", and
half of that was not happening. Now:

- `activity` rows for the file are deleted alongside the presences. The FK is
  `ON DELETE CASCADE`, which never fired because invalidation deliberately
  *keeps* the `journal_file` row, so the delete has to be explicit.
- every tick either set of rows belonged to is re-rolled, in order:
  `resolve_tick` rebuilds `presence_tick` from the observations that survive,
  then `attribute_tick` recomputes the attribution that reads it. Both rewrite
  their tick's rows rather than merging, so this converges whether or not it
  has run before.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.bgs.attribution import attribute_tick
from edbgs.bgs.resolver import resolve_tick
from edbgs.models.bgs import Activity, Tick
from edbgs.models.galaxy import PresenceObservation
from edbgs.models.ingest import JournalFile, RawEvent

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class InvalidationResult:
    """What one invalidation removed, for the audit entry and the operator."""

    journal_file_id: int
    raw_events_invalidated: int
    presences_deleted: int
    activities_deleted: int
    ticks_rerolled: int


async def invalidate_journal_file(
    session: AsyncSession,
    *,
    journal_file: JournalFile,
    actor_user_id: int,
    reason: str,
) -> InvalidationResult:
    """Invalidate one file and remove everything derived from it."""
    reason = reason.strip()
    if not reason:
        raise ValueError("an invalidation must record why")

    now = datetime.now(UTC)

    # Collected before the deletes, because afterwards there is nothing left
    # to say which ticks were touched.
    presence_ticks = (
        await session.execute(
            select(PresenceObservation.tick_id).where(
                PresenceObservation.journal_file_id == journal_file.id
            )
        )
    ).scalars()
    activity_ticks = (
        await session.execute(
            select(Activity.tick_id).where(Activity.journal_file_id == journal_file.id)
        )
    ).scalars()
    # A null `tick_id` is a row whose tick was never resolved - there is
    # nothing to re-roll for it. Filtered here rather than in SQL so the
    # narrowing is one the type checker can see.
    affected_ticks = {
        tick_id
        for tick_id in (*presence_ticks, *activity_ticks)
        if tick_id is not None
    }

    presences_deleted = (
        await session.execute(
            select(func.count()).where(
                PresenceObservation.journal_file_id == journal_file.id
            )
        )
    ).scalar_one()
    await session.execute(
        delete(PresenceObservation).where(
            PresenceObservation.journal_file_id == journal_file.id
        )
    )

    activities_deleted = (
        await session.execute(
            select(func.count()).where(Activity.journal_file_id == journal_file.id)
        )
    ).scalar_one()
    await session.execute(
        delete(Activity).where(Activity.journal_file_id == journal_file.id)
    )

    raw_result = await session.execute(
        update(RawEvent)
        .where(RawEvent.journal_file_id == journal_file.id, RawEvent.is_invalid.is_(False))
        .values(is_invalid=True)
        .returning(RawEvent.id)
    )
    raw_invalidated = len(raw_result.scalars().all())

    journal_file.invalidated_at = now
    journal_file.invalidated_by = actor_user_id
    journal_file.invalidation_reason = reason

    # Re-roll, in dependency order: `presence_tick` is rebuilt from the
    # observations that survive, then attribution is recomputed from it. A
    # tick that has since been deleted is skipped rather than failing the
    # invalidation - the rows pointing at it are already gone.
    rerolled = 0
    for tick_id in sorted(affected_ticks):
        tick = await session.get(Tick, tick_id)
        if tick is None:
            continue
        await resolve_tick(session, tick)
        await attribute_tick(session, tick)
        rerolled += 1

    logger.info(
        "ingest.file_invalidated",
        extra={
            "journal_file_id": journal_file.id,
            "actor_user_id": actor_user_id,
            "raw_events": raw_invalidated,
            "presences": presences_deleted,
            "activities": activities_deleted,
            "ticks_rerolled": rerolled,
        },
    )
    return InvalidationResult(
        journal_file_id=journal_file.id,
        raw_events_invalidated=raw_invalidated,
        presences_deleted=int(presences_deleted),
        activities_deleted=int(activities_deleted),
        ticks_rerolled=rerolled,
    )


async def quarantine_cmdr(
    session: AsyncSession, *, cmdr_id: int, actor_user_id: int, reason: str
) -> None:
    """Suspend derivation from a commander without deleting anything.

    "This is the response to a suspected edited journal (`FR-ATR-10`) — it
    stops the bleeding without destroying evidence." New submissions are
    still accepted and stored; they are excluded from derived data until an
    admin clears the flag.
    """
    from edbgs.models.identity import Cmdr

    cmdr = await session.get(Cmdr, cmdr_id)
    if cmdr is None:
        raise ValueError(f"no such commander: {cmdr_id}")

    cmdr.quarantined_at = datetime.now(UTC)
    cmdr.quarantined_by = actor_user_id
    cmdr.quarantine_reason = reason.strip() or None
    logger.info(
        "ingest.cmdr_quarantined",
        extra={"cmdr_id": cmdr_id, "actor_user_id": actor_user_id},
    )


async def release_cmdr(session: AsyncSession, *, cmdr_id: int) -> None:
    """Clear a quarantine flag."""
    from edbgs.models.identity import Cmdr

    cmdr = await session.get(Cmdr, cmdr_id)
    if cmdr is None:
        raise ValueError(f"no such commander: {cmdr_id}")
    cmdr.quarantined_at = None
    cmdr.quarantined_by = None
    cmdr.quarantine_reason = None
