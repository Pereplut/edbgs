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

Ticks and attribution re-rolling (the spec's steps 4-5) arrive with Phase 5
and 6, which is when those tables exist.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.models.galaxy import PresenceObservation
from edbgs.models.ingest import JournalFile, RawEvent

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class InvalidationResult:
    """What one invalidation removed, for the audit entry and the operator."""

    journal_file_id: int
    raw_events_invalidated: int
    presences_deleted: int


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

    logger.info(
        "ingest.file_invalidated",
        extra={
            "journal_file_id": journal_file.id,
            "actor_user_id": actor_user_id,
            "raw_events": raw_invalidated,
            "presences": presences_deleted,
        },
    )
    return InvalidationResult(
        journal_file_id=journal_file.id,
        raw_events_invalidated=raw_invalidated,
        presences_deleted=int(presences_deleted),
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
