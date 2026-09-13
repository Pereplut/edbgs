"""War, civil war and election tracking.

Implements `FR-BGS-02` — "war / civil war / election, participants, daily
score (won/lost days), stake if known, start and resolution".

06-PLAN.md phrases the acceptance criterion as "a war is detected from
faction states". The game gives something strictly better, and `D-30`
records the substitution: position events carry a `Conflicts[]` array naming
both sides, their stakes and their won-day scores. 933 such entries appear
across 277 files of the corpus. Faction states can say that two factions are
both at war; only the array says they are at war *with each other*, and
guessing the pairing in a system where three factions carry a war state is
how a tracker starts reporting confident nonsense.

Three shapes the real data forced:

- `Status` is `pending`, `active` or the **empty string**. Empty means the
  conflict is over — 59 of the 110 empty-status entries carry a 4-0 score,
  which is a finished war. `resolved` is our symbol for it.
- The winner is the side with more won days at the end. Equal days is a
  draw and leaves `winner_faction_id` null rather than picking one.
- A conflict that stops appearing in a system's array has ended, but only
  when somebody was there to see the array without it. Absence of an
  observation is not an observation of absence, so resolution by
  disappearance requires a later event *for that system* that carries the
  array.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.bgs.ticks import tick_containing
from edbgs.ingest.derive import FactionCache
from edbgs.ingest.events import ConflictEntry, PositionEvent
from edbgs.models.bgs import Conflict, ConflictDay
from edbgs.models.enums import ConflictStatus, ConflictType, ObservationSource
from edbgs.models.galaxy import Station
from edbgs.models.ingest import RawEvent

logger = logging.getLogger(__name__)

CONFLICT_BEARING_EVENTS = frozenset({"FSDJump", "Location", "CarrierJump"})
"""Events that carry the complete `Conflicts[]` array for a system.

All 933 corpus entries appear on one of these three. `Docked` carries no
array at all, which matters for resolution by absence: only an event that
would have listed a conflict is evidence that it is over.
"""

_STATUS_FROM_JOURNAL: dict[str, ConflictStatus] = {
    "pending": ConflictStatus.pending,
    "active": ConflictStatus.active,
    # The game writes an empty string for a conflict that is no longer
    # running. Mapping it to a symbol of ours is `D-30`.
    "": ConflictStatus.resolved,
}


def parse_status(raw: str) -> ConflictStatus | None:
    """Map a journal `Status` to ours, or `None` if it is unrecognised.

    Unrecognised rather than assumed: a new status symbol from a future game
    update should make the entry skipped and counted, not silently filed as
    whichever of ours happens to be closest.
    """
    return _STATUS_FROM_JOURNAL.get(raw.strip().lower())


def parse_type(raw: str) -> ConflictType | None:
    """Map `WarType` to ours. Symbols only, never localised text (rule 11)."""
    try:
        return ConflictType(raw.strip().lower())
    except ValueError:
        return None


@dataclass(frozen=True, slots=True)
class ConflictObservation:
    """One conflict as a single event saw it, with both sides ordered.

    `faction_a_id < faction_b_id` always, with `score_a`/`score_b` following
    the same swap, so two journals that list the sides in opposite orders
    produce one conflict rather than two mirror images of it.
    """

    system_address: int
    type: ConflictType
    status: ConflictStatus
    faction_a_id: int
    faction_b_id: int
    score_a: int
    score_b: int
    stake_a: str
    stake_b: str
    observed_at: datetime

    @property
    def winner_faction_id(self) -> int | None:
        """The side ahead on won days, or `None` for a draw.

        Only meaningful once the conflict is resolved; a draw genuinely has
        no winner and inventing one would be worse than a null.
        """
        if self.score_a > self.score_b:
            return self.faction_a_id
        if self.score_b > self.score_a:
            return self.faction_b_id
        return None


async def observation_from(
    session: AsyncSession,
    entry: ConflictEntry,
    *,
    system_address: int,
    observed_at: datetime,
    factions: FactionCache,
) -> ConflictObservation | None:
    """Resolve one `Conflicts[]` entry into faction ids and a canonical order.

    Returns `None` when the entry is unusable — an unknown war type, an
    unrecognised status, a missing side, or a faction name that resolves to
    a synthetic marker. Each of those is a reason to skip one entry, never a
    reason to fail the file.
    """
    if not entry.is_complete:
        return None
    conflict_type = parse_type(entry.war_type)
    status = parse_status(entry.status)
    if conflict_type is None or status is None:
        logger.info(
            "conflict.unrecognised_entry",
            extra={"war_type": entry.war_type, "status": entry.status},
        )
        return None

    first_id = await factions.id_for(session, entry.faction_1.name)
    second_id = await factions.id_for(session, entry.faction_2.name)
    if first_id is None or second_id is None or first_id == second_id:
        return None

    first = (first_id, entry.faction_1.won_days, entry.faction_1.stake)
    second = (second_id, entry.faction_2.won_days, entry.faction_2.stake)
    low, high = (first, second) if first[0] < second[0] else (second, first)

    return ConflictObservation(
        system_address=system_address,
        type=conflict_type,
        status=status,
        faction_a_id=low[0],
        faction_b_id=high[0],
        score_a=low[1],
        score_b=high[1],
        stake_a=low[2],
        stake_b=high[2],
        observed_at=observed_at,
    )


async def _stake_market_id(
    session: AsyncSession, *, system_address: int, station_name: str
) -> int | None:
    """Resolve a stake station name to its `MarketID` (domain rule 1).

    The journal gives a name; the key is the id. An unresolved name yields
    `None` rather than being stored as text, because a name we cannot place
    is not a station we can link to.
    """
    if not station_name.strip():
        return None
    return (
        await session.execute(
            select(Station.market_id).where(
                Station.system_address == system_address,
                Station.name == station_name.strip(),
            )
        )
    ).scalars().first()


async def _open_conflict_for(
    session: AsyncSession, observation: ConflictObservation
) -> Conflict | None:
    """The conflict an observation belongs to, resolved ones included.

    The backfill runs after conflicts have been resolved, so matching only
    on open rows would drop exactly the score lines of the wars that
    finished. Where the same two factions have fought more than once, the
    observation belongs to the row whose lifetime contains it.
    """
    candidates = (
        (
            await session.execute(
                select(Conflict)
                .where(
                    Conflict.system_address == observation.system_address,
                    Conflict.faction_a_id == observation.faction_a_id,
                    Conflict.faction_b_id == observation.faction_b_id,
                    Conflict.type == observation.type,
                )
                .order_by(Conflict.first_seen_at)
            )
        )
        .scalars()
        .all()
    )
    for conflict in candidates:
        if conflict.first_seen_at <= observation.observed_at <= conflict.last_seen_at:
            return conflict
    started = [
        conflict
        for conflict in candidates
        if conflict.first_seen_at <= observation.observed_at
    ]
    return started[-1] if started else None


async def record_observation(
    session: AsyncSession,
    observation: ConflictObservation,
    *,
    source: ObservationSource,
) -> Conflict:
    """Insert or advance the conflict this observation describes.

    Matches on the open conflict for `(system, pair, type)` — a partial
    unique index enforces that at most one is open at a time, so a second
    war between the same two factions months later is a new row rather than
    a resurrection of the old one.
    """
    existing = (
        await session.execute(
            select(Conflict).where(
                Conflict.system_address == observation.system_address,
                Conflict.faction_a_id == observation.faction_a_id,
                Conflict.faction_b_id == observation.faction_b_id,
                Conflict.type == observation.type,
                Conflict.status != ConflictStatus.resolved,
            )
        )
    ).scalars().first()

    tick = await tick_containing(session, observation.observed_at)
    stake_a = await _stake_market_id(
        session,
        system_address=observation.system_address,
        station_name=observation.stake_a,
    )
    stake_b = await _stake_market_id(
        session,
        system_address=observation.system_address,
        station_name=observation.stake_b,
    )

    if existing is None:
        conflict = Conflict(
            system_address=observation.system_address,
            type=observation.type,
            faction_a_id=observation.faction_a_id,
            faction_b_id=observation.faction_b_id,
            status=observation.status,
            started_tick_id=tick.id if tick else None,
            stake_a_market_id=stake_a,
            stake_b_market_id=stake_b,
            first_seen_at=observation.observed_at,
            last_seen_at=observation.observed_at,
        )
        if observation.status is ConflictStatus.resolved:
            conflict.resolved_tick_id = tick.id if tick else None
            conflict.winner_faction_id = observation.winner_faction_id
        session.add(conflict)
        await session.flush()
    else:
        conflict = existing
        # Out-of-order uploads are the norm, so an older observation may
        # arrive after a newer one. It may still contribute a score line for
        # its own tick, but it must not walk the conflict backwards.
        if observation.observed_at >= conflict.last_seen_at:
            conflict.last_seen_at = observation.observed_at
            conflict.status = observation.status
            if observation.status is ConflictStatus.resolved:
                conflict.resolved_tick_id = tick.id if tick else None
                conflict.winner_faction_id = observation.winner_faction_id
        if observation.observed_at < conflict.first_seen_at:
            conflict.first_seen_at = observation.observed_at
            conflict.started_tick_id = tick.id if tick else None
        conflict.stake_a_market_id = conflict.stake_a_market_id or stake_a
        conflict.stake_b_market_id = conflict.stake_b_market_id or stake_b

    if tick is not None:
        await _record_day(session, conflict, observation, tick_id=tick.id, source=source)
    return conflict


async def _record_day(
    session: AsyncSession,
    conflict: Conflict,
    observation: ConflictObservation,
    *,
    tick_id: int,
    source: ObservationSource,
) -> None:
    """Write this tick's score line, keeping the latest observation of it.

    Where two observations land in the same tick, the one observed later
    wins — the `where` clause makes that true regardless of the order the
    files were uploaded in, so re-uploading a file or uploading two files
    backwards produces the same score line either way. Re-running it changes
    nothing, which is what ingestion being idempotent requires.
    """
    await session.execute(
        pg_insert(ConflictDay)
        .values(
            conflict_id=conflict.id,
            tick_id=tick_id,
            score_a=observation.score_a,
            score_b=observation.score_b,
            status=observation.status,
            observed_at=observation.observed_at,
            source=source,
        )
        .on_conflict_do_update(
            index_elements=[ConflictDay.conflict_id, ConflictDay.tick_id],
            set_={
                "score_a": observation.score_a,
                "score_b": observation.score_b,
                "status": observation.status,
                "observed_at": observation.observed_at,
                "source": source,
            },
            where=ConflictDay.__table__.c.observed_at < observation.observed_at,
        )
    )


async def record_event_conflicts(
    session: AsyncSession,
    event: PositionEvent,
    *,
    factions: FactionCache,
    source: ObservationSource,
) -> int:
    """Record every conflict one position event reports, and close the rest.

    The array is the complete list for that system at that moment, so a
    conflict we were tracking that is absent from it has ended. That is the
    only sound way to resolve a conflict nobody saw finish — and it needs a
    real observation of the system, which is why it happens here rather than
    on a timer.
    """
    if event.system_address is None:
        return 0

    seen: set[tuple[int, int, ConflictType]] = set()
    written = 0
    for entry in event.conflicts:
        observation = await observation_from(
            session,
            entry,
            system_address=event.system_address,
            observed_at=event.timestamp,
            factions=factions,
        )
        if observation is None:
            continue
        await record_observation(session, observation, source=source)
        seen.add(
            (observation.faction_a_id, observation.faction_b_id, observation.type)
        )
        written += 1

    # Only an event that carries the array at all is evidence of absence. A
    # `Docked` event has no `Conflicts[]` and says nothing either way.
    if event.event in CONFLICT_BEARING_EVENTS and event.factions:
        await close_absent(
            session,
            system_address=event.system_address,
            still_open=seen,
            observed_at=event.timestamp,
        )
    return written


async def close_absent(
    session: AsyncSession,
    *,
    system_address: int,
    still_open: set[tuple[int, int, ConflictType]],
    observed_at: datetime,
) -> int:
    """Resolve conflicts absent from an observation of their own system.

    The winner comes from the last score line recorded, which is the last
    thing anybody saw. A conflict that ends without a score line, or with a
    level one, is resolved with no winner rather than a guessed one.
    """
    open_conflicts = (
        await session.execute(
            select(Conflict).where(
                Conflict.system_address == system_address,
                Conflict.status != ConflictStatus.resolved,
                # A conflict first seen *after* this observation cannot be
                # closed by it: uploads arrive out of order.
                Conflict.last_seen_at <= observed_at,
            )
        )
    ).scalars().all()

    tick = await tick_containing(session, observed_at)
    closed = 0
    for conflict in open_conflicts:
        key = (conflict.faction_a_id, conflict.faction_b_id, conflict.type)
        if key in still_open:
            continue
        last = (
            await session.execute(
                select(ConflictDay)
                .where(ConflictDay.conflict_id == conflict.id)
                .order_by(ConflictDay.observed_at.desc())
                .limit(1)
            )
        ).scalars().first()
        conflict.status = ConflictStatus.resolved
        conflict.resolved_tick_id = tick.id if tick else None
        conflict.last_seen_at = observed_at
        if last is not None and last.score_a != last.score_b:
            conflict.winner_faction_id = (
                conflict.faction_a_id
                if last.score_a > last.score_b
                else conflict.faction_b_id
            )
        closed += 1

    if closed:
        logger.info(
            "conflict.closed_by_absence",
            extra={"system_address": system_address, "count": closed},
        )
    return closed


async def backfill_conflict_days(
    session: AsyncSession, *, since: datetime | None = None
) -> int:
    """Write the score lines that had no tick to belong to when they arrived.

    Ticks are detected *after* the events that reveal them, so at ingest
    time `tick_containing` almost always returns `None` for a fresh journal
    and the score line is skipped — the conflict is stored, its day-by-day
    history is not. That is the same ordering problem Phase 5 solved for
    activity rows with a nullable FK and a reconciler, but `conflict_day` is
    keyed `(conflict_id, tick_id)` and cannot hold a null half of its own
    key.

    So the lines are rebuilt from the retained raw events instead, which is
    what `D-08` keeps them for: "raw journal lines stored, derived rows
    carry `parser_version` — enables full reprocessing". Re-running this is
    safe, and correcting a tick window and re-running it moves the lines to
    the tick that now contains them.
    """
    statement = (
        select(RawEvent.timestamp, RawEvent.system_address, RawEvent.payload, RawEvent.source)
        .where(
            RawEvent.event.in_(CONFLICT_BEARING_EVENTS),
            RawEvent.system_address.is_not(None),
            RawEvent.is_invalid.is_(False),
        )
        .order_by(RawEvent.timestamp)
    )
    if since is not None:
        statement = statement.where(RawEvent.timestamp >= since)

    factions = FactionCache()
    written = 0
    for timestamp, system_address, payload, source in await session.execute(statement):
        entries = payload.get("Conflicts")
        if not isinstance(entries, list) or not entries:
            continue
        tick = await tick_containing(session, timestamp)
        if tick is None:
            # Still outside every detected window — an event before the
            # first tick, or inside a gap. It stays rebuildable next time.
            continue
        for raw in entries:
            if not isinstance(raw, dict):
                continue
            observation = await observation_from(
                session,
                ConflictEntry.model_validate(raw),
                system_address=int(system_address),
                observed_at=timestamp,
                factions=factions,
            )
            if observation is None:
                continue
            conflict = await _open_conflict_for(session, observation)
            if conflict is None:
                continue
            await _record_day(
                session, conflict, observation, tick_id=tick.id, source=source
            )
            written += 1
    return written


async def conflicts_in_systems(
    session: AsyncSession,
    system_addresses: set[int],
    *,
    include_resolved: bool = False,
    limit: int = 200,
) -> list[Conflict]:
    """Conflicts in the squadron's monitored systems, active first."""
    if not system_addresses:
        return []
    statement = (
        select(Conflict)
        .where(Conflict.system_address.in_(system_addresses))
        .order_by(Conflict.status, Conflict.last_seen_at.desc())
        .limit(limit)
    )
    if not include_resolved:
        statement = statement.where(Conflict.status != ConflictStatus.resolved)
    return list((await session.execute(statement)).scalars().all())


async def days_for(session: AsyncSession, conflict_id: int) -> list[ConflictDay]:
    """The score line series for one conflict, oldest first."""
    return list(
        (
            await session.execute(
                select(ConflictDay)
                .where(ConflictDay.conflict_id == conflict_id)
                .order_by(ConflictDay.observed_at)
            )
        )
        .scalars()
        .all()
    )
