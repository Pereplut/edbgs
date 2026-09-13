"""Tick detection and window assignment.

Implements FR-BGS-07 and 03-ARCHITECTURE.md "Tick detection".

The BGS tick is roughly daily and moves. Two signals are specified:

1. a **community tick API**, polled by the worker — precise, but which API
   is `OQ-02` and still unanswered, so `fetch_api_tick` is a documented seam
   rather than a guess at somebody's endpoint;
2. **inference from our own data**, which is implemented here in full.

Inference is deliberately conservative. "A tick boundary is inferred when
influence values for the same (system, faction) change across observations
from several *independent* systems within a short window. A single system
changing is not enough; NPC/BGS noise and mis-set clocks produce false
positives." So a candidate needs `MIN_SYSTEMS_AGREEING` distinct systems to
move together, and the resulting tick is marked `inferred` with modest
confidence — provisional, and every view built on it says so.

A tick is stored as a half-open window `[window_start, window_end)`, not an
instant, because that is what the data supports: inference can only bound
the change between the last observation before it and the first after it.
Windows may not overlap, which the schema enforces.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.models.bgs import Tick
from edbgs.models.enums import TickSource
from edbgs.models.galaxy import PresenceObservation

logger = logging.getLogger(__name__)

# How many distinct systems must move together before a boundary is a tick.
# Two is the smallest number that is not "a single system changing", which
# the spec rules out explicitly.
MIN_SYSTEMS_AGREEING = 2

# Influence is a fraction; changes smaller than this are float noise and
# rounding in the client, not BGS movement.
INFLUENCE_EPSILON = 1e-6

# Observations this far apart cannot be two sides of one boundary. The BGS
# tick is roughly daily, so a gap wider than this is two ticks or a gap in
# coverage, and treating it as one boundary would produce a window so wide
# that bucketing by it means nothing.
MAX_BOUNDARY_GAP = timedelta(hours=12)

# Candidate boundaries closer together than this are the same tick seen
# from different systems, which is exactly what agreement looks like.
AGREEMENT_WINDOW = timedelta(hours=3)

# 03-ARCHITECTURE.md names this edge case: "no tick for > 36 h (Frontier
# maintenance)". Reported, not corrected — a missing tick is a fact about
# the game, and inventing one to fill the gap would be worse.
EXPECTED_MAX_TICK_GAP = timedelta(hours=36)

INFERRED_CONFIDENCE = 0.6
API_CONFIRMED_CONFIDENCE = 0.95


@dataclass(frozen=True, slots=True)
class Boundary:
    """One observed influence change, bounding a tick between two moments."""

    system_address: int
    faction_id: int
    before_at: datetime
    after_at: datetime
    before_influence: float
    after_influence: float

    @property
    def midpoint(self) -> datetime:
        return self.before_at + (self.after_at - self.before_at) / 2


@dataclass(frozen=True, slots=True)
class TickCandidate:
    """A boundary several systems agree on."""

    window_start: datetime
    window_end: datetime
    systems: set[int]

    @property
    def systems_agreeing(self) -> int:
        return len(self.systems)


async def find_boundaries(
    session: AsyncSession, *, since: datetime, until: datetime
) -> list[Boundary]:
    """Find every influence change in the window, per `(system, faction)`.

    Reads `presence_observation` rather than `presence_tick`, because ticks
    are what this is trying to discover — resolving first would be circular.
    """
    statement = (
        select(
            PresenceObservation.system_address,
            PresenceObservation.faction_id,
            PresenceObservation.observed_at,
            PresenceObservation.influence,
        )
        .where(
            PresenceObservation.observed_at >= since,
            PresenceObservation.observed_at <= until,
            PresenceObservation.influence.is_not(None),
        )
        .order_by(
            PresenceObservation.system_address,
            PresenceObservation.faction_id,
            PresenceObservation.observed_at,
        )
    )

    boundaries: list[Boundary] = []
    previous_key: tuple[int, int] | None = None
    previous_at: datetime | None = None
    previous_influence: float | None = None

    for system_address, faction_id, observed_at, influence in await session.execute(
        statement
    ):
        key = (int(system_address), int(faction_id))
        if key != previous_key:
            previous_key, previous_at, previous_influence = key, observed_at, influence
            continue

        if (
            previous_at is not None
            and previous_influence is not None
            and abs(influence - previous_influence) > INFLUENCE_EPSILON
            and observed_at - previous_at <= MAX_BOUNDARY_GAP
        ):
            boundaries.append(
                Boundary(
                    system_address=key[0],
                    faction_id=key[1],
                    before_at=previous_at,
                    after_at=observed_at,
                    before_influence=previous_influence,
                    after_influence=influence,
                )
            )

        previous_at, previous_influence = observed_at, influence

    return boundaries


def cluster_boundaries(boundaries: list[Boundary]) -> list[TickCandidate]:
    """Group boundaries that agree, and keep only those several systems share.

    The window of a candidate is the **intersection** of its members' bounds,
    not their union: every contributing system says the tick happened after
    its own `before` and before its own `after`, so the tightest interval
    consistent with all of them is `[max(before), min(after))`. Taking the
    union instead would widen the window with every agreeing system, which is
    exactly backwards.
    """
    if not boundaries:
        return []

    ordered = sorted(boundaries, key=lambda item: item.midpoint)
    candidates: list[TickCandidate] = []
    group: list[Boundary] = [ordered[0]]

    def flush(members: list[Boundary]) -> None:
        systems = {member.system_address for member in members}
        if len(systems) < MIN_SYSTEMS_AGREEING:
            return
        start = max(member.before_at for member in members)
        end = min(member.after_at for member in members)
        if end <= start:
            # The members' bounds do not actually overlap; they are not
            # evidence of one boundary after all.
            return
        candidates.append(TickCandidate(window_start=start, window_end=end, systems=systems))

    for boundary in ordered[1:]:
        if boundary.midpoint - group[-1].midpoint <= AGREEMENT_WINDOW:
            group.append(boundary)
        else:
            flush(group)
            group = [boundary]
    flush(group)

    return candidates


async def overlapping_tick(
    session: AsyncSession, start: datetime, end: datetime
) -> Tick | None:
    """The existing tick whose window overlaps `[start, end)`, if any."""
    statement = select(Tick).where(
        and_(Tick.window_start < end, Tick.window_end > start)
    )
    return (await session.execute(statement)).scalars().first()


async def record_tick(
    session: AsyncSession,
    *,
    window_start: datetime,
    window_end: datetime,
    source: TickSource,
    confidence: float,
    systems_agreeing: int,
    note: str | None = None,
) -> Tick | None:
    """Store a tick, unless one already covers that window.

    Returns None when an overlapping tick exists: re-running detection over
    the same data must not create a second tick for the same event, and the
    schema would refuse it anyway.
    """
    existing = await overlapping_tick(session, window_start, window_end)
    if existing is not None:
        return None

    tick = Tick(
        window_start=window_start,
        window_end=window_end,
        source=source,
        confidence=confidence,
        systems_agreeing=systems_agreeing,
        note=note,
    )
    session.add(tick)
    await session.flush()
    logger.info(
        "tick.recorded",
        extra={
            "tick_id": tick.id,
            "window_start": window_start.isoformat(),
            "window_end": window_end.isoformat(),
            "source": source.value,
            "systems": systems_agreeing,
        },
    )
    return tick


async def detect_ticks(
    session: AsyncSession, *, since: datetime, until: datetime | None = None
) -> list[Tick]:
    """Infer ticks from observed influence movement (`FR-BGS-07`)."""
    until = until or datetime.now(UTC)
    boundaries = await find_boundaries(session, since=since, until=until)
    candidates = cluster_boundaries(boundaries)

    recorded: list[Tick] = []
    for candidate in candidates:
        tick = await record_tick(
            session,
            window_start=candidate.window_start,
            window_end=candidate.window_end,
            source=TickSource.inferred,
            confidence=INFERRED_CONFIDENCE,
            systems_agreeing=candidate.systems_agreeing,
            note=f"inferred from {candidate.systems_agreeing} independent systems",
        )
        if tick is not None:
            recorded.append(tick)
    return recorded


async def tick_containing(session: AsyncSession, moment: datetime) -> Tick | None:
    """The tick whose `[window_start, window_end)` contains `moment`."""
    statement = select(Tick).where(
        Tick.window_start <= moment, Tick.window_end > moment
    )
    return (await session.execute(statement)).scalars().first()


async def tick_for_timestamp(session: AsyncSession, moment: datetime) -> Tick | None:
    """The tick an event at `moment` belongs to.

    Containment first; otherwise the most recent tick that ended at or before
    it. An event between two ticks belongs to the period the earlier one
    opened — that is what "the tick this happened in" means to a player, and
    a window is only ever a bound on when the recalculation ran.
    """
    inside = await tick_containing(session, moment)
    if inside is not None:
        return inside

    statement = (
        select(Tick)
        .where(Tick.window_end <= moment)
        .order_by(Tick.window_end.desc())
        .limit(1)
    )
    return (await session.execute(statement)).scalars().first()


async def gaps_exceeding(
    session: AsyncSession, *, threshold: timedelta = EXPECTED_MAX_TICK_GAP
) -> list[tuple[datetime, datetime]]:
    """Periods longer than `threshold` with no tick.

    03-ARCHITECTURE.md lists "no tick for > 36 h (Frontier maintenance)" as an
    edge case to handle explicitly. Handling it means *reporting* it: a
    missing tick is a fact about the game, and manufacturing one to fill the
    gap would put invented boundaries into influence history.
    """
    ticks = list(
        (await session.execute(select(Tick).order_by(Tick.window_start))).scalars().all()
    )
    gaps: list[tuple[datetime, datetime]] = []
    for earlier, later in zip(ticks, ticks[1:], strict=False):
        if later.window_start - earlier.window_end > threshold:
            gaps.append((earlier.window_end, later.window_start))
    return gaps


async def fetch_api_tick(session: AsyncSession) -> Tick | None:
    """The community tick API signal — **not implemented** (`OQ-02`).

    `FR-BGS-07` specifies two signals and this is the other one. Which API to
    use, and whether it is reachable from the deployment host, is `OQ-02` and
    still open; 07-OPEN-QUESTIONS.md notes it "determines whether ticks are
    `api_confirmed` or permanently `inferred`".

    Guessing at somebody's endpoint would be worse than leaving this empty:
    a wrong URL fails loudly, but a *plausible* one that returns a different
    project's notion of a tick would write confident, wrong boundaries into
    influence history. Until the question is answered, ticks stay `inferred`
    and every view says so.

    When it is answered, the work is: fetch, compare against the inferred
    window, and promote to `api_confirmed` with `API_CONFIRMED_CONFIDENCE`
    where the two agree within tolerance.
    """
    raise NotImplementedError(
        "OQ-02 is unanswered: no community tick API has been chosen. "
        "Ticks are inferred from observed influence movement until it is."
    )


async def promote_to_confirmed(
    session: AsyncSession, tick: Tick, *, api_timestamp: datetime
) -> bool:
    """Mark an inferred tick confirmed when the API agrees with it.

    Ready for whenever `OQ-02` is answered: the comparison is containment,
    which is the only test that makes sense between a precise timestamp and
    a bounded window.
    """
    if not (tick.window_start <= api_timestamp < tick.window_end):
        return False
    tick.source = TickSource.api_confirmed
    tick.confidence = API_CONFIRMED_CONFIDENCE
    tick.detected_at = api_timestamp
    return True


async def recent_ticks(session: AsyncSession, *, limit: int = 30) -> list[Tick]:
    statement = select(Tick).order_by(Tick.window_start.desc()).limit(limit)
    return list((await session.execute(statement)).scalars().all())


async def ticks_in_range(
    session: AsyncSession, *, start: datetime, end: datetime
) -> list[Tick]:
    statement = (
        select(Tick)
        .where(or_(Tick.window_start >= start, Tick.window_end > start))
        .where(Tick.window_start <= end)
        .order_by(Tick.window_start)
    )
    return list((await session.execute(statement)).scalars().all())
