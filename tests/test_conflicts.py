"""Conflict tracking end to end.

Covers the Phase 6 acceptance criterion "a war is detected from faction
states, tracked day by day, and marked resolved with a winner" — with the
substitution `D-30` records: detection is from the game's own `Conflicts[]`
array rather than from faction state lists, because only the array says who
is fighting whom.

Requires a real Postgres — marked `db`.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.bgs.conflicts import (
    backfill_conflict_days,
    conflicts_in_systems,
    days_for,
    observation_from,
    record_event_conflicts,
    record_observation,
)
from edbgs.ingest import partitions
from edbgs.ingest.derive import FactionCache
from edbgs.ingest.events import ConflictEntry, PositionEvent
from edbgs.models.bgs import Conflict, ConflictDay, Tick
from edbgs.models.enums import ConflictStatus, ConflictType, ObservationSource, TickSource
from edbgs.models.galaxy import Faction, StarSystem, Station
from edbgs.models.ingest import RawEvent

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

BASE = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
SYSTEM = 3000000000001

ALPHA = "Alpha Progressive Party"
BETA = "Order of Beta"


async def _seed(session: AsyncSession) -> None:
    session.add(StarSystem(system_address=SYSTEM, name="Conflict Test"))
    await session.flush()


async def _tick(session: AsyncSession, *, day: int) -> Tick:
    """One tick per day, so score lines land in distinct buckets."""
    tick = Tick(
        window_start=BASE + timedelta(days=day),
        window_end=BASE + timedelta(days=day, hours=1),
        source=TickSource.inferred,
        confidence=0.6,
    )
    session.add(tick)
    await session.flush()
    return tick


def _event(
    *,
    at: datetime,
    entries: list[dict[str, object]],
    event: str = "FSDJump",
) -> PositionEvent:
    """A position event shaped the way the real journals shape one."""
    return PositionEvent.model_validate(
        {
            "timestamp": at.isoformat().replace("+00:00", "Z"),
            "event": event,
            "StarSystem": "Conflict Test",
            "SystemAddress": SYSTEM,
            "Factions": [{"Name": ALPHA, "Influence": 0.5}, {"Name": BETA, "Influence": 0.5}],
            "Conflicts": entries,
        }
    )


def _entry(
    *, status: str, won_a: int, won_b: int, war_type: str = "war"
) -> dict[str, object]:
    return {
        "WarType": war_type,
        "Status": status,
        "Faction1": {"Name": ALPHA, "Stake": "Spark Passage", "WonDays": won_a},
        "Faction2": {"Name": BETA, "Stake": "", "WonDays": won_b},
    }


class TestDetection:
    async def test_a_war_is_detected_and_stored(self, ingest_db: AsyncSession) -> None:
        await _seed(ingest_db)
        await _tick(ingest_db, day=0)
        event = _event(
            at=BASE + timedelta(minutes=10),
            entries=[_entry(status="active", won_a=0, won_b=0)],
        )

        written = await record_event_conflicts(
            ingest_db,
            event,
            factions=FactionCache(),
            source=ObservationSource.journal,
        )
        await ingest_db.flush()

        assert written == 1
        conflict = (await ingest_db.execute(select(Conflict))).scalar_one()
        assert conflict.type is ConflictType.war
        assert conflict.status is ConflictStatus.active
        assert conflict.system_address == SYSTEM

    async def test_the_faction_pair_is_ordered_so_the_same_war_is_one_row(
        self, ingest_db: AsyncSession
    ) -> None:
        """Two journals listing the sides in opposite orders are one conflict."""
        await _seed(ingest_db)
        await _tick(ingest_db, day=0)
        factions = FactionCache()

        forwards = _event(
            at=BASE + timedelta(minutes=10),
            entries=[_entry(status="active", won_a=1, won_b=0)],
        )
        backwards = PositionEvent.model_validate(
            {
                "timestamp": (BASE + timedelta(minutes=20)).isoformat().replace("+00:00", "Z"),
                "event": "FSDJump",
                "StarSystem": "Conflict Test",
                "SystemAddress": SYSTEM,
                "Factions": [{"Name": ALPHA}, {"Name": BETA}],
                "Conflicts": [
                    {
                        "WarType": "war",
                        "Status": "active",
                        "Faction1": {"Name": BETA, "Stake": "", "WonDays": 0},
                        "Faction2": {"Name": ALPHA, "Stake": "Spark Passage", "WonDays": 1},
                    }
                ],
            }
        )

        await record_event_conflicts(
            ingest_db, forwards, factions=factions, source=ObservationSource.journal
        )
        await record_event_conflicts(
            ingest_db, backwards, factions=factions, source=ObservationSource.journal
        )
        await ingest_db.flush()

        conflicts = (await ingest_db.execute(select(Conflict))).scalars().all()
        assert len(conflicts) == 1
        assert conflicts[0].faction_a_id < conflicts[0].faction_b_id

    async def test_the_stake_resolves_to_a_market_id(
        self, ingest_db: AsyncSession
    ) -> None:
        """A station name is display text; the `MarketID` is the key (rule 1)."""
        await _seed(ingest_db)
        ingest_db.add(
            Station(
                market_id=42424242,
                system_address=SYSTEM,
                name="Spark Passage",
                station_type="Coriolis",
            )
        )
        await _tick(ingest_db, day=0)
        await ingest_db.flush()

        await record_event_conflicts(
            ingest_db,
            _event(
                at=BASE + timedelta(minutes=10),
                entries=[_entry(status="active", won_a=0, won_b=0)],
            ),
            factions=FactionCache(),
            source=ObservationSource.journal,
        )
        await ingest_db.flush()

        conflict = (await ingest_db.execute(select(Conflict))).scalar_one()
        # Alpha holds the named stake, and Alpha may be either side of the
        # canonical ordering, so check the pair rather than a fixed column.
        assert 42424242 in {conflict.stake_a_market_id, conflict.stake_b_market_id}
        assert None in {conflict.stake_a_market_id, conflict.stake_b_market_id}

    async def test_an_unknown_war_type_is_skipped_not_stored(
        self, ingest_db: AsyncSession
    ) -> None:
        await _seed(ingest_db)
        await _tick(ingest_db, day=0)
        event = _event(
            at=BASE + timedelta(minutes=10),
            entries=[_entry(status="active", won_a=0, won_b=0, war_type="skirmish")],
        )
        written = await record_event_conflicts(
            ingest_db, event, factions=FactionCache(), source=ObservationSource.journal
        )
        await ingest_db.flush()
        assert written == 0
        assert (await ingest_db.execute(select(Conflict))).scalars().all() == []


class TestDayByDay:
    """"tracked day by day" — one score line per tick (`FR-BGS-02`)."""

    async def test_scores_accumulate_one_line_per_tick(
        self, ingest_db: AsyncSession
    ) -> None:
        await _seed(ingest_db)
        factions = FactionCache()
        expected = [(0, 0), (1, 0), (1, 1), (2, 1)]
        for day, (won_a, won_b) in enumerate(expected):
            await _tick(ingest_db, day=day)
            await record_event_conflicts(
                ingest_db,
                _event(
                    at=BASE + timedelta(days=day, minutes=10),
                    entries=[_entry(status="active", won_a=won_a, won_b=won_b)],
                ),
                factions=factions,
                source=ObservationSource.journal,
            )
        await ingest_db.flush()

        conflict = (await ingest_db.execute(select(Conflict))).scalar_one()
        days = await days_for(ingest_db, conflict.id)
        assert len(days) == 4
        assert [(day.score_a, day.score_b) for day in days] == expected

    async def test_two_observations_in_one_tick_keep_the_later(
        self, ingest_db: AsyncSession
    ) -> None:
        """Idempotence: re-ingesting a file must not add a second line."""
        await _seed(ingest_db)
        await _tick(ingest_db, day=0)
        factions = FactionCache()

        for minutes, score in ((10, 1), (40, 2)):
            await record_event_conflicts(
                ingest_db,
                _event(
                    at=BASE + timedelta(minutes=minutes),
                    entries=[_entry(status="active", won_a=score, won_b=0)],
                ),
                factions=factions,
                source=ObservationSource.journal,
            )
        await ingest_db.flush()

        rows = (await ingest_db.execute(select(ConflictDay))).scalars().all()
        assert len(rows) == 1
        assert rows[0].score_a == 2

    async def test_an_out_of_order_upload_does_not_walk_the_score_back(
        self, ingest_db: AsyncSession
    ) -> None:
        """Files arrive in any order (`FR-ING-09`); the later observation wins."""
        await _seed(ingest_db)
        await _tick(ingest_db, day=0)
        factions = FactionCache()

        await record_event_conflicts(
            ingest_db,
            _event(
                at=BASE + timedelta(minutes=40),
                entries=[_entry(status="active", won_a=2, won_b=0)],
            ),
            factions=factions,
            source=ObservationSource.journal,
        )
        await record_event_conflicts(
            ingest_db,
            _event(
                at=BASE + timedelta(minutes=10),
                entries=[_entry(status="active", won_a=1, won_b=0)],
            ),
            factions=factions,
            source=ObservationSource.journal,
        )
        await ingest_db.flush()

        row = (await ingest_db.execute(select(ConflictDay))).scalar_one()
        assert row.score_a == 2


class TestResolution:
    """"marked resolved with a winner"."""

    async def test_an_empty_status_resolves_it_with_the_leader_as_winner(
        self, ingest_db: AsyncSession
    ) -> None:
        """`D-30`: the game writes `""` for a conflict that is over."""
        await _seed(ingest_db)
        factions = FactionCache()
        await _tick(ingest_db, day=0)
        await record_event_conflicts(
            ingest_db,
            _event(
                at=BASE + timedelta(minutes=10),
                entries=[_entry(status="active", won_a=3, won_b=1)],
            ),
            factions=factions,
            source=ObservationSource.journal,
        )
        await _tick(ingest_db, day=1)
        await record_event_conflicts(
            ingest_db,
            _event(
                at=BASE + timedelta(days=1, minutes=10),
                entries=[_entry(status="", won_a=4, won_b=1)],
            ),
            factions=factions,
            source=ObservationSource.journal,
        )
        await ingest_db.flush()

        conflict = (await ingest_db.execute(select(Conflict))).scalar_one()
        alpha_id = (
            await ingest_db.execute(select(Faction.id).where(Faction.name == ALPHA))
        ).scalar_one()
        assert conflict.status is ConflictStatus.resolved
        assert conflict.winner_faction_id == alpha_id
        assert conflict.resolved_tick_id is not None

    async def test_a_level_score_resolves_without_a_winner(
        self, ingest_db: AsyncSession
    ) -> None:
        """A draw is a real outcome. Picking a side would be inventing one."""
        await _seed(ingest_db)
        await _tick(ingest_db, day=0)
        await record_event_conflicts(
            ingest_db,
            _event(
                at=BASE + timedelta(minutes=10),
                entries=[_entry(status="", won_a=2, won_b=2)],
            ),
            factions=FactionCache(),
            source=ObservationSource.journal,
        )
        await ingest_db.flush()

        conflict = (await ingest_db.execute(select(Conflict))).scalar_one()
        assert conflict.status is ConflictStatus.resolved
        assert conflict.winner_faction_id is None

    async def test_disappearing_from_a_later_visit_resolves_it(
        self, ingest_db: AsyncSession
    ) -> None:
        """The array is the complete list, so absence from it ends the conflict."""
        await _seed(ingest_db)
        factions = FactionCache()
        await _tick(ingest_db, day=0)
        await record_event_conflicts(
            ingest_db,
            _event(
                at=BASE + timedelta(minutes=10),
                entries=[_entry(status="active", won_a=4, won_b=2)],
            ),
            factions=factions,
            source=ObservationSource.journal,
        )
        await _tick(ingest_db, day=1)
        await record_event_conflicts(
            ingest_db,
            _event(at=BASE + timedelta(days=1, minutes=10), entries=[]),
            factions=factions,
            source=ObservationSource.journal,
        )
        await ingest_db.flush()

        conflict = (await ingest_db.execute(select(Conflict))).scalar_one()
        alpha_id = (
            await ingest_db.execute(select(Faction.id).where(Faction.name == ALPHA))
        ).scalar_one()
        assert conflict.status is ConflictStatus.resolved
        assert conflict.winner_faction_id == alpha_id

    async def test_an_event_without_the_array_closes_nothing(
        self, ingest_db: AsyncSession
    ) -> None:
        """Absence of an observation is not an observation of absence.

        A `Docked` event carries no `Conflicts[]` and no `Factions[]`. Using
        it as evidence that a war ended would resolve every conflict the
        moment somebody landed.
        """
        await _seed(ingest_db)
        factions = FactionCache()
        await _tick(ingest_db, day=0)
        await record_event_conflicts(
            ingest_db,
            _event(
                at=BASE + timedelta(minutes=10),
                entries=[_entry(status="active", won_a=1, won_b=0)],
            ),
            factions=factions,
            source=ObservationSource.journal,
        )
        docked = PositionEvent.model_validate(
            {
                "timestamp": (BASE + timedelta(hours=2)).isoformat().replace("+00:00", "Z"),
                "event": "Docked",
                "StarSystem": "Conflict Test",
                "SystemAddress": SYSTEM,
                "MarketID": 7,
            }
        )
        await record_event_conflicts(
            ingest_db, docked, factions=factions, source=ObservationSource.journal
        )
        await ingest_db.flush()

        conflict = (await ingest_db.execute(select(Conflict))).scalar_one()
        assert conflict.status is ConflictStatus.active

    async def test_a_new_war_between_the_same_factions_is_a_new_row(
        self, ingest_db: AsyncSession
    ) -> None:
        """The open-pair index is partial, so history does not block a rematch."""
        await _seed(ingest_db)
        factions = FactionCache()
        await _tick(ingest_db, day=0)
        await record_event_conflicts(
            ingest_db,
            _event(
                at=BASE + timedelta(minutes=10),
                entries=[_entry(status="", won_a=4, won_b=0)],
            ),
            factions=factions,
            source=ObservationSource.journal,
        )
        await _tick(ingest_db, day=30)
        await record_event_conflicts(
            ingest_db,
            _event(
                at=BASE + timedelta(days=30, minutes=10),
                entries=[_entry(status="pending", won_a=0, won_b=0)],
            ),
            factions=factions,
            source=ObservationSource.journal,
        )
        await ingest_db.flush()

        conflicts = (await ingest_db.execute(select(Conflict))).scalars().all()
        assert len(conflicts) == 2
        assert {conflict.status for conflict in conflicts} == {
            ConflictStatus.resolved,
            ConflictStatus.pending,
        }


class TestQueries:
    async def test_the_system_view_excludes_other_systems(
        self, ingest_db: AsyncSession
    ) -> None:
        await _seed(ingest_db)
        await _tick(ingest_db, day=0)
        await record_event_conflicts(
            ingest_db,
            _event(
                at=BASE + timedelta(minutes=10),
                entries=[_entry(status="active", won_a=0, won_b=0)],
            ),
            factions=FactionCache(),
            source=ObservationSource.journal,
        )
        await ingest_db.flush()

        assert len(await conflicts_in_systems(ingest_db, {SYSTEM})) == 1
        assert await conflicts_in_systems(ingest_db, {999}) == []
        assert await conflicts_in_systems(ingest_db, set()) == []


class TestObservationMapping:
    async def test_the_winner_is_the_side_with_more_won_days(
        self, ingest_db: AsyncSession
    ) -> None:
        await _seed(ingest_db)
        entry = ConflictEntry.model_validate(_entry(status="", won_a=4, won_b=2))
        observation = await observation_from(
            ingest_db,
            entry,
            system_address=SYSTEM,
            observed_at=BASE,
            factions=FactionCache(),
        )
        assert observation is not None
        alpha_id = (
            await ingest_db.execute(select(Faction.id).where(Faction.name == ALPHA))
        ).scalar_one()
        assert observation.winner_faction_id == alpha_id

    async def test_recording_without_a_tick_still_stores_the_conflict(
        self, ingest_db: AsyncSession
    ) -> None:
        """Ticks are detected after the fact, so a conflict may arrive first.

        The score line waits for a tick to bucket it into; the conflict
        itself must not be lost in the meantime.
        """
        await _seed(ingest_db)
        entry = ConflictEntry.model_validate(_entry(status="active", won_a=1, won_b=0))
        observation = await observation_from(
            ingest_db,
            entry,
            system_address=SYSTEM,
            observed_at=BASE,
            factions=FactionCache(),
        )
        assert observation is not None
        conflict = await record_observation(
            ingest_db, observation, source=ObservationSource.journal
        )
        await ingest_db.flush()

        assert conflict.id is not None
        assert conflict.started_tick_id is None
        assert (await ingest_db.execute(select(ConflictDay))).scalars().all() == []


class TestConflictDayBackfill:
    """Score lines survive the fact that ticks are detected after the event.

    At ingest time `tick_containing` returns `None` for a fresh journal —
    the tick that contains the observation has not been inferred yet — so
    the score line is skipped and only the conflict itself is stored. The
    backfill rebuilds the lines from the retained raw events (`D-08`) once
    the ticks exist. Without it `conflict_day` would be empty in production
    while looking perfectly correct in any test that created its ticks
    first, which is how this gap was actually found.
    """

    async def _ingest_with_conflict(
        self, session: AsyncSession, *, at: datetime, won_a: int, won_b: int
    ) -> None:
        """Store a raw event carrying `Conflicts[]`, the way ingest does."""
        event = _event(
            at=at, entries=[_entry(status="active", won_a=won_a, won_b=won_b)]
        )
        await partitions.ensure_partition(session, at)
        session.add(
            RawEvent(
                event="FSDJump",
                timestamp=at,
                system_address=SYSTEM,
                payload=event.model_dump(by_alias=True, mode="json"),
                source=ObservationSource.journal,
                dedup_hash=at.isoformat().encode()[:32].ljust(32, b"0"),
                parser_version=1,
            )
        )
        await record_event_conflicts(
            session,
            event,
            factions=FactionCache(),
            source=ObservationSource.journal,
        )
        await session.flush()

    async def test_lines_are_rebuilt_once_the_ticks_exist(
        self, ingest_db: AsyncSession
    ) -> None:
        await _seed(ingest_db)

        # Ingest first, with no ticks detected yet.
        await self._ingest_with_conflict(
            ingest_db, at=BASE + timedelta(minutes=10), won_a=1, won_b=0
        )
        await self._ingest_with_conflict(
            ingest_db, at=BASE + timedelta(days=1, minutes=10), won_a=2, won_b=0
        )
        assert (await ingest_db.execute(select(ConflictDay))).scalars().all() == []
        # The conflict itself was not lost, which is the point.
        assert (await ingest_db.execute(select(Conflict))).scalar_one() is not None

        # Now the ticks arrive, as the worker cycle would detect them.
        await _tick(ingest_db, day=0)
        await _tick(ingest_db, day=1)
        written = await backfill_conflict_days(ingest_db)
        await ingest_db.flush()

        assert written == 2
        conflict = (await ingest_db.execute(select(Conflict))).scalar_one()
        series = await days_for(ingest_db, conflict.id)
        assert [(day.score_a, day.score_b) for day in series] == [(1, 0), (2, 0)]

    async def test_running_it_twice_writes_nothing_new(
        self, ingest_db: AsyncSession
    ) -> None:
        """It runs on every worker cycle, so it has to be idempotent."""
        await _seed(ingest_db)
        await self._ingest_with_conflict(
            ingest_db, at=BASE + timedelta(minutes=10), won_a=1, won_b=0
        )
        await _tick(ingest_db, day=0)

        await backfill_conflict_days(ingest_db)
        await backfill_conflict_days(ingest_db)
        await ingest_db.flush()

        rows = (await ingest_db.execute(select(ConflictDay))).scalars().all()
        assert len(rows) == 1
        assert rows[0].score_a == 1

    async def test_an_invalidated_event_contributes_no_line(
        self, ingest_db: AsyncSession
    ) -> None:
        """`FR-ING-16`: invalidating a source removes what it derived."""
        await _seed(ingest_db)
        await self._ingest_with_conflict(
            ingest_db, at=BASE + timedelta(minutes=10), won_a=3, won_b=1
        )
        await _tick(ingest_db, day=0)
        await ingest_db.execute(update(RawEvent).values(is_invalid=True))
        await ingest_db.flush()

        assert await backfill_conflict_days(ingest_db) == 0
