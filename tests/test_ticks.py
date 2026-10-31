"""Tick detection, resolution and reconciliation.

Covers the two Phase 5 acceptance bullets about ticks:

- "Influence deltas per tick match hand-computed values for a fixture
  spanning three ticks."
- "Correcting a tick window reassigns the affected activity rows."

The three-tick fixture is written out longhand with the expected deltas in a
table beside it, so the test is a statement of the arithmetic rather than a
restatement of whatever the code happens to produce.

Requires a real Postgres — marked `db`.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.bgs import resolver, ticks
from edbgs.models.bgs import Activity, PresenceTick, Tick
from edbgs.models.enums import (
    SOURCE_RANK,
    ActivityType,
    ActivityUnit,
    ObservationSource,
    TickSource,
)
from edbgs.models.galaxy import Faction, PresenceObservation, StarSystem
from edbgs.models.identity import Cmdr

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

DAY = timedelta(days=1)
BASE = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)

SYSTEM_A = 1000000000001
SYSTEM_B = 1000000000002


async def _seed_systems(session: AsyncSession) -> tuple[int, int]:
    session.add(StarSystem(system_address=SYSTEM_A, name="Alpha"))
    session.add(StarSystem(system_address=SYSTEM_B, name="Beta"))
    home = Faction(name="Home Faction")
    rival = Faction(name="Rival Faction")
    session.add_all([home, rival])
    await session.flush()
    return home.id, rival.id


async def _observe(
    session: AsyncSession,
    *,
    system_address: int,
    faction_id: int,
    influence: float,
    at: datetime,
    source: ObservationSource = ObservationSource.journal,
) -> None:
    session.add(
        PresenceObservation(
            system_address=system_address,
            faction_id=faction_id,
            influence=influence,
            state="None",
            active_states=[],
            pending_states=[],
            recovering_states=[],
            is_controlling=False,
            observed_at=at,
            source=source,
            source_rank=SOURCE_RANK[source],
            parser_version=1,
        )
    )


class TestInference:
    """FR-BGS-07: a tick needs several *independent* systems to agree."""

    async def test_one_system_moving_is_not_a_tick(
        self, ingest_db: AsyncSession
    ) -> None:
        """"A single system changing is not enough" (03-ARCHITECTURE.md).

        NPC drift and a mis-set clock both look exactly like this.
        """
        home_id, _rival_id = await _seed_systems(ingest_db)
        await _observe(
            ingest_db, system_address=SYSTEM_A, faction_id=home_id, influence=0.50, at=BASE
        )
        await _observe(
            ingest_db,
            system_address=SYSTEM_A,
            faction_id=home_id,
            influence=0.55,
            at=BASE + timedelta(hours=2),
        )
        await ingest_db.commit()

        detected = await ticks.detect_ticks(ingest_db, since=BASE - DAY)
        await ingest_db.commit()

        assert detected == []

    async def test_two_systems_moving_together_is_a_tick(
        self, ingest_db: AsyncSession
    ) -> None:
        home_id, _rival_id = await _seed_systems(ingest_db)
        for system in (SYSTEM_A, SYSTEM_B):
            await _observe(
                ingest_db,
                system_address=system,
                faction_id=home_id,
                influence=0.50,
                at=BASE,
            )
            await _observe(
                ingest_db,
                system_address=system,
                faction_id=home_id,
                influence=0.55,
                at=BASE + timedelta(hours=2),
            )
        await ingest_db.commit()

        detected = await ticks.detect_ticks(ingest_db, since=BASE - DAY)
        await ingest_db.commit()

        assert len(detected) == 1
        tick = detected[0]
        assert tick.source is TickSource.inferred
        assert tick.systems_agreeing == 2
        # The window is the intersection of the members' bounds, so it sits
        # between the last observation before and the first after.
        assert tick.window_start == BASE
        assert tick.window_end == BASE + timedelta(hours=2)

    async def test_detection_is_idempotent(self, ingest_db: AsyncSession) -> None:
        """Re-running over the same data must not create a second tick."""
        home_id, _ = await _seed_systems(ingest_db)
        for system in (SYSTEM_A, SYSTEM_B):
            await _observe(
                ingest_db, system_address=system, faction_id=home_id, influence=0.50, at=BASE
            )
            await _observe(
                ingest_db,
                system_address=system,
                faction_id=home_id,
                influence=0.55,
                at=BASE + timedelta(hours=2),
            )
        await ingest_db.commit()

        await ticks.detect_ticks(ingest_db, since=BASE - DAY)
        await ingest_db.commit()
        await ticks.detect_ticks(ingest_db, since=BASE - DAY)
        await ingest_db.commit()

        assert (
            await ingest_db.execute(select(func.count()).select_from(Tick))
        ).scalar_one() == 1

    async def test_overlapping_ticks_are_refused_by_the_schema(
        self, ingest_db: AsyncSession
    ) -> None:
        """04-DATA-MODEL.md: "Constraint: no overlapping windows"."""
        from sqlalchemy.exc import IntegrityError

        ingest_db.add(
            Tick(
                window_start=BASE,
                window_end=BASE + timedelta(hours=4),
                source=TickSource.inferred,
                confidence=0.6,
            )
        )
        await ingest_db.commit()

        ingest_db.add(
            Tick(
                window_start=BASE + timedelta(hours=2),
                window_end=BASE + timedelta(hours=6),
                source=TickSource.inferred,
                confidence=0.6,
            )
        )
        with pytest.raises(IntegrityError):
            await ingest_db.commit()
        await ingest_db.rollback()


class TestThreeTickDeltas:
    """"Influence deltas per tick match hand-computed values for a fixture
    spanning three ticks." (06-PLAN.md Phase 5)

    The fixture, written out so the arithmetic is visible:

    | tick | Home in Alpha | delta   | Rival in Alpha | delta   |
    |------|---------------|---------|----------------|---------|
    | 1    | 0.500         | —       | 0.300          | —       |
    | 2    | 0.560         | +0.060  | 0.250          | -0.050  |
    | 3    | 0.545         | -0.015  | 0.280          | +0.030  |

    Tick 1 has no delta because there is no previous tick — which is not the
    same as a delta of zero.
    """

    EXPECTED = [
        (0.500, None, 0.300, None),
        (0.560, 0.060, 0.250, -0.050),
        (0.545, -0.015, 0.280, 0.030),
    ]

    async def _build(self, session: AsyncSession) -> tuple[int, int, list[Tick]]:
        home_id, rival_id = await _seed_systems(session)

        # Three ticks, one per day, each a two-hour window.
        made: list[Tick] = []
        for index in range(3):
            start = BASE + index * DAY
            tick = Tick(
                window_start=start,
                window_end=start + timedelta(hours=2),
                source=TickSource.inferred,
                confidence=0.6,
                systems_agreeing=2,
            )
            session.add(tick)
            made.append(tick)
        await session.flush()

        # One observation per cell per tick, inside each window. A second
        # system moves too, so the fixture is not a single-system artefact.
        for index, (home_influence, _hd, rival_influence, _rd) in enumerate(self.EXPECTED):
            at = BASE + index * DAY + timedelta(minutes=30)
            await _observe(
                session,
                system_address=SYSTEM_A,
                faction_id=home_id,
                influence=home_influence,
                at=at,
            )
            await _observe(
                session,
                system_address=SYSTEM_A,
                faction_id=rival_id,
                influence=rival_influence,
                at=at,
            )
            await _observe(
                session,
                system_address=SYSTEM_B,
                faction_id=home_id,
                influence=home_influence,
                at=at,
            )
        await session.commit()
        return home_id, rival_id, made

    async def test_deltas_match_the_hand_computed_table(
        self, ingest_db: AsyncSession
    ) -> None:
        home_id, rival_id, made = await self._build(ingest_db)

        await resolver.resolve_all(ingest_db)
        await ingest_db.commit()

        for index, (home_influence, home_delta, rival_influence, rival_delta) in enumerate(
            self.EXPECTED
        ):
            tick_id = made[index].id
            home = await ingest_db.get(PresenceTick, (tick_id, SYSTEM_A, home_id))
            rival = await ingest_db.get(PresenceTick, (tick_id, SYSTEM_A, rival_id))
            assert home is not None and rival is not None

            assert home.influence == pytest.approx(home_influence)
            assert rival.influence == pytest.approx(rival_influence)

            if home_delta is None:
                assert home.influence_delta is None, "no previous tick means no delta"
                assert rival.influence_delta is None
            else:
                assert home.influence_delta == pytest.approx(home_delta, abs=1e-9)
                assert rival.influence_delta == pytest.approx(rival_delta, abs=1e-9)

    async def test_resolving_twice_produces_the_same_answer(
        self, ingest_db: AsyncSession
    ) -> None:
        """Resolution is a pure function of the observations."""
        home_id, _rival_id, made = await self._build(ingest_db)

        await resolver.resolve_all(ingest_db)
        await ingest_db.commit()
        first = [
            (row.influence, row.influence_delta)
            for row in (await ingest_db.execute(select(PresenceTick).order_by(
                PresenceTick.tick_id, PresenceTick.system_address, PresenceTick.faction_id
            ))).scalars().all()
        ]

        await resolver.resolve_all(ingest_db)
        await ingest_db.commit()
        second = [
            (row.influence, row.influence_delta)
            for row in (await ingest_db.execute(select(PresenceTick).order_by(
                PresenceTick.tick_id, PresenceTick.system_address, PresenceTick.faction_id
            ))).scalars().all()
        ]

        assert first == second


class TestPrecedenceWithinATick:
    """FR-BGS-08/09: precedence decides, and losers are retained."""

    async def test_a_journal_beats_eddn_for_the_same_cell(
        self, ingest_db: AsyncSession
    ) -> None:
        home_id, _rival_id = await _seed_systems(ingest_db)
        tick = Tick(
            window_start=BASE,
            window_end=BASE + timedelta(hours=4),
            source=TickSource.inferred,
            confidence=0.6,
        )
        ingest_db.add(tick)
        await ingest_db.flush()

        at = BASE + timedelta(hours=1)
        await _observe(
            ingest_db,
            system_address=SYSTEM_A,
            faction_id=home_id,
            influence=0.42,
            at=at,
            source=ObservationSource.eddn,
        )
        await _observe(
            ingest_db,
            system_address=SYSTEM_A,
            faction_id=home_id,
            influence=0.55,
            at=at,
            source=ObservationSource.journal,
        )
        await ingest_db.commit()

        await resolver.resolve_tick(ingest_db, tick)
        await ingest_db.commit()

        resolved = await ingest_db.get(PresenceTick, (tick.id, SYSTEM_A, home_id))
        assert resolved is not None
        assert resolved.influence == pytest.approx(0.55)
        assert resolved.resolved_source is ObservationSource.journal
        # `FR-BGS-09`: the disagreement is recorded rather than hidden.
        assert resolved.is_disputed is True

        # And the losing observation is retained.
        assert (
            await ingest_db.execute(
                select(func.count()).select_from(PresenceObservation)
            )
        ).scalar_one() == 2

    async def test_agreeing_sources_are_not_disputed(
        self, ingest_db: AsyncSession
    ) -> None:
        home_id, _ = await _seed_systems(ingest_db)
        tick = Tick(
            window_start=BASE,
            window_end=BASE + timedelta(hours=4),
            source=TickSource.inferred,
            confidence=0.6,
        )
        ingest_db.add(tick)
        await ingest_db.flush()

        for source in (ObservationSource.eddn, ObservationSource.journal):
            await _observe(
                ingest_db,
                system_address=SYSTEM_A,
                faction_id=home_id,
                influence=0.55,
                at=BASE + timedelta(hours=1),
                source=source,
            )
        await ingest_db.commit()

        await resolver.resolve_tick(ingest_db, tick)
        await ingest_db.commit()

        resolved = await ingest_db.get(PresenceTick, (tick.id, SYSTEM_A, home_id))
        assert resolved is not None and resolved.is_disputed is False


class TestReconciliation:
    """"Correcting a tick window reassigns the affected activity rows."
    (06-PLAN.md Phase 5)
    """

    async def _activity_at(
        self, session: AsyncSession, cmdr_id: int, at: datetime
    ) -> Activity:
        activity = Activity(
            cmdr_id=cmdr_id,
            system_address=SYSTEM_A,
            activity_type=ActivityType.bounty_issued,
            magnitude=1000,
            unit=ActivityUnit.credits,
            occurred_at=at,
            parser_version=1,
        )
        session.add(activity)
        await session.flush()
        return activity

    async def test_correcting_a_window_moves_the_rows(
        self, ingest_db: AsyncSession
    ) -> None:
        await _seed_systems(ingest_db)
        cmdr = Cmdr(fid="F1")
        ingest_db.add(cmdr)
        await ingest_db.flush()

        early = Tick(
            window_start=BASE,
            window_end=BASE + timedelta(hours=2),
            source=TickSource.inferred,
            confidence=0.6,
        )
        late = Tick(
            window_start=BASE + timedelta(hours=6),
            window_end=BASE + timedelta(hours=8),
            source=TickSource.inferred,
            confidence=0.6,
        )
        ingest_db.add_all([early, late])
        await ingest_db.flush()

        # An action at 07:00 after BASE — inside the later tick.
        activity = await self._activity_at(
            ingest_db, cmdr.id, BASE + timedelta(hours=7)
        )
        await resolver.reconcile(ingest_db)
        await ingest_db.commit()
        await ingest_db.refresh(activity)
        assert activity.tick_id == late.id

        # The later tick's window turns out to have been wrong: it actually
        # ran earlier, and this action fell outside it.
        await resolver.correct_tick_window(
            ingest_db,
            late,
            window_start=BASE + timedelta(hours=3),
            window_end=BASE + timedelta(hours=4),
        )
        await ingest_db.commit()
        await ingest_db.refresh(activity)

        assert activity.tick_id is None, "the row must leave the tick it no longer belongs to"

        # And widening it again reclaims the row.
        await resolver.correct_tick_window(
            ingest_db,
            late,
            window_start=BASE + timedelta(hours=3),
            window_end=BASE + timedelta(hours=9),
        )
        await ingest_db.commit()
        await ingest_db.refresh(activity)
        assert activity.tick_id == late.id

    async def test_an_action_before_any_tick_has_no_tick(
        self, ingest_db: AsyncSession
    ) -> None:
        """Forcing it into the nearest tick would put it in an attribution."""
        await _seed_systems(ingest_db)
        cmdr = Cmdr(fid="F1")
        ingest_db.add(cmdr)
        await ingest_db.flush()

        ingest_db.add(
            Tick(
                window_start=BASE + DAY,
                window_end=BASE + DAY + timedelta(hours=2),
                source=TickSource.inferred,
                confidence=0.6,
            )
        )
        activity = await self._activity_at(ingest_db, cmdr.id, BASE)
        await resolver.reconcile(ingest_db)
        await ingest_db.commit()
        await ingest_db.refresh(activity)

        assert activity.tick_id is None


class TestTickGaps:
    """03-ARCHITECTURE.md names "no tick for > 36 h" as an edge case."""

    async def test_a_long_gap_is_reported_not_filled(
        self, ingest_db: AsyncSession
    ) -> None:
        ingest_db.add(
            Tick(
                window_start=BASE,
                window_end=BASE + timedelta(hours=1),
                source=TickSource.inferred,
                confidence=0.6,
            )
        )
        ingest_db.add(
            Tick(
                window_start=BASE + timedelta(hours=60),
                window_end=BASE + timedelta(hours=61),
                source=TickSource.inferred,
                confidence=0.6,
            )
        )
        await ingest_db.commit()

        gaps = await ticks.gaps_exceeding(ingest_db)

        assert len(gaps) == 1
        # Reported only: the gap is a fact about the game, and inventing a
        # tick to fill it would put a made-up boundary into history.
        assert (
            await ingest_db.execute(select(func.count()).select_from(Tick))
        ).scalar_one() == 2


class TestApiPromotion:
    """`OQ-02` is answered, so the API half is live (`D-35`).

    The client and the promote-or-record path are covered in
    `test_tick_api.py`, against bodies taken from the live service. What
    stays here is the containment rule itself, which is the part of the
    comparison that belongs to tick detection rather than to the client.
    """

    async def test_promotion_is_containment(self, ingest_db: AsyncSession) -> None:
        """The only sensible test between a precise instant and a window."""
        tick = Tick(
            window_start=BASE,
            window_end=BASE + timedelta(hours=4),
            source=TickSource.inferred,
            confidence=0.6,
        )
        ingest_db.add(tick)
        await ingest_db.flush()

        assert await ticks.promote_to_confirmed(
            ingest_db, tick, api_timestamp=BASE + timedelta(hours=1)
        )
        assert tick.source is TickSource.api_confirmed
        assert float(tick.confidence) == pytest.approx(ticks.API_CONFIRMED_CONFIDENCE)

        outside = Tick(
            window_start=BASE + timedelta(hours=5),
            window_end=BASE + timedelta(hours=6),
            source=TickSource.inferred,
            confidence=0.6,
        )
        ingest_db.add(outside)
        await ingest_db.flush()
        assert not await ticks.promote_to_confirmed(
            ingest_db, outside, api_timestamp=BASE
        )
        assert outside.source is TickSource.inferred

    async def test_the_window_end_is_exclusive(self, ingest_db: AsyncSession) -> None:
        """`[window_start, window_end)`: a timestamp on the end is the next tick's."""
        tick = Tick(
            window_start=BASE,
            window_end=BASE + timedelta(hours=1),
            source=TickSource.inferred,
            confidence=0.6,
        )
        ingest_db.add(tick)
        await ingest_db.flush()

        assert not await ticks.promote_to_confirmed(
            ingest_db, tick, api_timestamp=BASE + timedelta(hours=1)
        )
        assert await ticks.promote_to_confirmed(ingest_db, tick, api_timestamp=BASE)
