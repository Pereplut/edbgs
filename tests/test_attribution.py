"""Attribution rollup and the divergence flag.

Covers the Phase 6 acceptance criteria that need a database (06-PLAN.md):

- "For a tick with known pilot activity, the panel shows observed delta, the
  contributing actions, the explained score and the residual."
- "A tick with no recorded activity shows the full delta as residual,
  labelled as unaccounted."
- "A journal presence value diverging from EDDN for the same tick beyond
  tolerance is flagged for officer review rather than overwriting silently,
  and quarantining the CMDR removes their rows from attribution
  (`FR-ATR-10`)."

The arithmetic is written out rather than recomputed from the model, so a
change to the weights fails these tests loudly instead of quietly agreeing
with itself.

"No screen presents the explained score as a predicted influence percentage"
is asserted in `tests/test_attribution_views.py`, which needs no database —
a rule about what the software may claim should not go unchecked whenever
Postgres is not running.

Requires a real Postgres — marked `db`.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.bgs import resolver
from edbgs.bgs.attribution import DIVERGENCE_TOLERANCE, attribute_tick, divergent_cells
from edbgs.bgs.weights import HALF_CLAIM_SCORE, MODEL_VERSION, WEIGHTS
from edbgs.ingest.invalidation import invalidate_journal_file
from edbgs.models.bgs import Activity, Attribution, Tick
from edbgs.models.enums import (
    SOURCE_RANK,
    ActivityType,
    ActivityUnit,
    JournalFileStatus,
    JournalSource,
    ObservationSource,
    TickSource,
)
from edbgs.models.galaxy import Faction, PresenceObservation, StarSystem
from edbgs.models.identity import Cmdr
from edbgs.models.ingest import JournalFile
from identity_fixtures import make_user

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

BASE = datetime(2026, 4, 1, 12, 0, tzinfo=UTC)
SYSTEM = 2000000000001


async def _seed(session: AsyncSession) -> tuple[int, int]:
    session.add(StarSystem(system_address=SYSTEM, name="Attribution Test"))
    home = Faction(name="Home Faction")
    rival = Faction(name="Rival Faction")
    session.add_all([home, rival])
    await session.flush()
    return home.id, rival.id


async def _two_ticks(session: AsyncSession) -> tuple[Tick, Tick]:
    """Two consecutive ticks, so the second one has a delta to explain."""
    first = Tick(
        window_start=BASE,
        window_end=BASE + timedelta(hours=1),
        source=TickSource.inferred,
        confidence=0.6,
    )
    second = Tick(
        window_start=BASE + timedelta(days=1),
        window_end=BASE + timedelta(days=1, hours=1),
        source=TickSource.inferred,
        confidence=0.6,
    )
    session.add_all([first, second])
    await session.flush()
    return first, second


async def _observe(
    session: AsyncSession,
    *,
    faction_id: int,
    influence: float,
    at: datetime,
    source: ObservationSource = ObservationSource.journal,
    cmdr_id: int | None = None,
) -> None:
    session.add(
        PresenceObservation(
            system_address=SYSTEM,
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
            cmdr_id=cmdr_id,
            parser_version=1,
        )
    )


async def _cmdr(session: AsyncSession, fid: str = "F1") -> Cmdr:
    cmdr = Cmdr(fid=fid)
    session.add(cmdr)
    await session.flush()
    return cmdr


async def _activity(
    session: AsyncSession,
    *,
    cmdr_id: int,
    tick_id: int,
    beneficiary_id: int | None = None,
    harmed_id: int | None = None,
    activity_type: ActivityType = ActivityType.mission_completed,
    magnitude: float = 1.0,
    unit: ActivityUnit = ActivityUnit.occurrences,
    at: datetime | None = None,
) -> Activity:
    activity = Activity(
        cmdr_id=cmdr_id,
        tick_id=tick_id,
        system_address=SYSTEM,
        beneficiary_faction_id=beneficiary_id,
        harmed_faction_id=harmed_id,
        activity_type=activity_type,
        magnitude=magnitude,
        unit=unit,
        occurred_at=at or (BASE + timedelta(days=1, minutes=10)),
        parser_version=1,
    )
    session.add(activity)
    await session.flush()
    return activity


class TestPanelWithActivity:
    """"observed delta, the contributing actions, the explained score and the
    residual" — all four, for a tick with known pilot activity.
    """

    async def test_all_four_quantities_are_present(
        self, ingest_db: AsyncSession
    ) -> None:
        home_id, _rival_id = await _seed(ingest_db)
        first, second = await _two_ticks(ingest_db)
        cmdr = await _cmdr(ingest_db)

        # 40.0% then 41.2%: an observed rise of 1.2 influence points.
        await _observe(ingest_db, faction_id=home_id, influence=0.400, at=BASE)
        await _observe(
            ingest_db,
            faction_id=home_id,
            influence=0.412,
            at=BASE + timedelta(days=1, minutes=30),
        )
        # Four completed missions for the home faction. Missions are counted
        # in occurrences, so the score is 4 x the mission weight exactly.
        for _ in range(4):
            await _activity(
                ingest_db, cmdr_id=cmdr.id, tick_id=second.id, beneficiary_id=home_id
            )
        await ingest_db.flush()

        await resolver.resolve_tick(ingest_db, first)
        await resolver.resolve_tick(ingest_db, second)
        result = await attribute_tick(ingest_db, second)

        assert result.cells_with_activity == 1
        row = (
            await ingest_db.execute(
                select(Attribution).where(
                    Attribution.tick_id == second.id, Attribution.faction_id == home_id
                )
            )
        ).scalar_one()

        expected_score = 4 * WEIGHTS[ActivityType.mission_completed]
        assert row.observed_delta is not None
        assert row.residual is not None
        assert float(row.observed_delta) == pytest.approx(0.012, abs=1e-6)
        assert float(row.explained_score) == pytest.approx(expected_score)
        assert row.activity_count == 4
        assert row.model_version == MODEL_VERSION

        # The residual is the movement not accounted for, and it is strictly
        # smaller than the movement because our pilots did something.
        residual = float(row.residual)
        assert 0 < residual < 0.012
        share = expected_score / (expected_score + HALF_CLAIM_SCORE)
        assert residual == pytest.approx(0.012 * (1 - share), abs=1e-9)

    async def test_breakdown_names_the_contributing_actions(
        self, ingest_db: AsyncSession
    ) -> None:
        """"the contributing actions" — per type, with counts and totals."""
        home_id, _ = await _seed(ingest_db)
        first, second = await _two_ticks(ingest_db)
        cmdr = await _cmdr(ingest_db)

        await _observe(ingest_db, faction_id=home_id, influence=0.40, at=BASE)
        await _observe(
            ingest_db,
            faction_id=home_id,
            influence=0.42,
            at=BASE + timedelta(days=1, minutes=30),
        )
        await _activity(
            ingest_db, cmdr_id=cmdr.id, tick_id=second.id, beneficiary_id=home_id
        )
        await _activity(
            ingest_db,
            cmdr_id=cmdr.id,
            tick_id=second.id,
            beneficiary_id=home_id,
            activity_type=ActivityType.bounty_redeemed,
            magnitude=2_000_000.0,
            unit=ActivityUnit.credits,
        )
        await ingest_db.flush()

        await resolver.resolve_tick(ingest_db, first)
        await resolver.resolve_tick(ingest_db, second)
        await attribute_tick(ingest_db, second)

        row = (
            await ingest_db.execute(
                select(Attribution).where(
                    Attribution.tick_id == second.id, Attribution.faction_id == home_id
                )
            )
        ).scalar_one()
        breakdown = row.breakdown or {}
        assert set(breakdown) == {"mission_completed", "bounty_redeemed"}
        assert breakdown["mission_completed"]["count"] == 1
        assert breakdown["bounty_redeemed"]["magnitude"] == pytest.approx(2_000_000.0)
        # 2 million credits scale to 2.0 before the weight is applied.
        assert breakdown["bounty_redeemed"]["score"] == pytest.approx(
            2 * WEIGHTS[ActivityType.bounty_redeemed]
        )

    async def test_harm_scores_negatively_for_the_harmed_faction(
        self, ingest_db: AsyncSession
    ) -> None:
        """Direction is structural: the same row is `+` for one side, `-` for the other."""
        home_id, rival_id = await _seed(ingest_db)
        first, second = await _two_ticks(ingest_db)
        cmdr = await _cmdr(ingest_db)

        for faction_id, before, after in (
            (home_id, 0.40, 0.42),
            (rival_id, 0.30, 0.28),
        ):
            await _observe(ingest_db, faction_id=faction_id, influence=before, at=BASE)
            await _observe(
                ingest_db,
                faction_id=faction_id,
                influence=after,
                at=BASE + timedelta(days=1, minutes=30),
            )
        await _activity(
            ingest_db,
            cmdr_id=cmdr.id,
            tick_id=second.id,
            beneficiary_id=home_id,
            harmed_id=rival_id,
        )
        await ingest_db.flush()

        await resolver.resolve_tick(ingest_db, first)
        await resolver.resolve_tick(ingest_db, second)
        await attribute_tick(ingest_db, second)

        rows = {
            row.faction_id: row
            for row in (
                await ingest_db.execute(
                    select(Attribution).where(Attribution.tick_id == second.id)
                )
            ).scalars()
        }
        assert float(rows[home_id].explained_score) > 0
        assert float(rows[rival_id].explained_score) < 0
        # The rival fell, and our action explains part of that fall.
        rival_row = rows[rival_id]
        assert rival_row.residual is not None
        rival_residual = float(rival_row.residual)
        assert -0.02 < rival_residual < 0


class TestPanelWithoutActivity:
    """"A tick with no recorded activity shows the full delta as residual,
    labelled as unaccounted."
    """

    async def test_the_whole_delta_is_residual(self, ingest_db: AsyncSession) -> None:
        home_id, _ = await _seed(ingest_db)
        first, second = await _two_ticks(ingest_db)

        await _observe(ingest_db, faction_id=home_id, influence=0.40, at=BASE)
        await _observe(
            ingest_db,
            faction_id=home_id,
            influence=0.375,
            at=BASE + timedelta(days=1, minutes=30),
        )
        await ingest_db.flush()

        await resolver.resolve_tick(ingest_db, first)
        await resolver.resolve_tick(ingest_db, second)
        result = await attribute_tick(ingest_db, second)

        assert result.cells_with_activity == 0
        row = (
            await ingest_db.execute(
                select(Attribution).where(Attribution.tick_id == second.id)
            )
        ).scalar_one()
        assert float(row.explained_score) == 0.0
        assert row.activity_count == 0
        # Exactly the delta, not an approximation of it.
        assert row.residual is not None
        assert row.observed_delta is not None
        assert float(row.residual) == pytest.approx(float(row.observed_delta), abs=1e-9)

    async def test_a_first_sighting_has_no_delta_and_no_residual(
        self, ingest_db: AsyncSession
    ) -> None:
        """No previous tick is not the same as no change."""
        home_id, _ = await _seed(ingest_db)
        _first, second = await _two_ticks(ingest_db)
        await _observe(
            ingest_db,
            faction_id=home_id,
            influence=0.40,
            at=BASE + timedelta(days=1, minutes=30),
        )
        await ingest_db.flush()

        await resolver.resolve_tick(ingest_db, second)
        await attribute_tick(ingest_db, second)

        row = (
            await ingest_db.execute(
                select(Attribution).where(Attribution.tick_id == second.id)
            )
        ).scalar_one()
        assert row.observed_delta is None
        assert row.residual is None


class TestDivergence:
    """`FR-ATR-10`: flagged for review, never silently overwritten."""

    async def _diverging_tick(
        self, session: AsyncSession, *, gap: float
    ) -> tuple[Tick, int, Cmdr]:
        home_id, _ = await _seed(session)
        first, second = await _two_ticks(session)
        cmdr = await _cmdr(session)

        await _observe(session, faction_id=home_id, influence=0.40, at=BASE)
        inside = BASE + timedelta(days=1, minutes=30)
        await _observe(
            session,
            faction_id=home_id,
            influence=0.45,
            at=inside,
            source=ObservationSource.journal,
            cmdr_id=cmdr.id,
        )
        await _observe(
            session,
            faction_id=home_id,
            influence=0.45 - gap,
            at=inside,
            source=ObservationSource.eddn,
        )
        await session.flush()
        await resolver.resolve_tick(session, first)
        await resolver.resolve_tick(session, second)
        return second, home_id, cmdr

    async def test_a_wide_gap_is_flagged(self, ingest_db: AsyncSession) -> None:
        tick, home_id, _cmdr = await self._diverging_tick(
            ingest_db, gap=DIVERGENCE_TOLERANCE * 2
        )
        result = await attribute_tick(ingest_db, tick)
        assert result.cells_divergent == 1

        row = (
            await ingest_db.execute(
                select(Attribution).where(
                    Attribution.tick_id == tick.id, Attribution.faction_id == home_id
                )
            )
        ).scalar_one()
        assert row.is_divergent
        assert row.divergence is not None
        assert float(row.divergence) == pytest.approx(DIVERGENCE_TOLERANCE * 2)

    async def test_a_narrow_gap_is_not_flagged(self, ingest_db: AsyncSession) -> None:
        """Two observations either side of a boundary legitimately differ."""
        tick, _home_id, _cmdr = await self._diverging_tick(
            ingest_db, gap=DIVERGENCE_TOLERANCE / 2
        )
        result = await attribute_tick(ingest_db, tick)
        assert result.cells_divergent == 0

    async def test_nothing_is_overwritten_by_the_flag(
        self, ingest_db: AsyncSession
    ) -> None:
        """"rather than silently overwriting": both observations survive."""
        tick, home_id, _cmdr = await self._diverging_tick(
            ingest_db, gap=DIVERGENCE_TOLERANCE * 2
        )
        await attribute_tick(ingest_db, tick)

        kept = (
            await ingest_db.execute(
                select(PresenceObservation.source).where(
                    PresenceObservation.faction_id == home_id,
                    PresenceObservation.observed_at >= tick.window_start,
                )
            )
        ).scalars().all()
        assert set(kept) == {ObservationSource.journal, ObservationSource.eddn}

    async def test_the_review_list_finds_it(self, ingest_db: AsyncSession) -> None:
        tick, _home_id, _cmdr = await self._diverging_tick(
            ingest_db, gap=DIVERGENCE_TOLERANCE * 3
        )
        await attribute_tick(ingest_db, tick)
        rows = await divergent_cells(ingest_db, system_addresses={SYSTEM})
        assert len(rows) == 1
        # And a squadron that does not monitor the system sees nothing.
        assert await divergent_cells(ingest_db, system_addresses={999}) == []


class TestQuarantine:
    """"quarantining the CMDR removes their rows from attribution"."""

    async def test_a_quarantined_cmdr_stops_contributing(
        self, ingest_db: AsyncSession
    ) -> None:
        home_id, _ = await _seed(ingest_db)
        first, second = await _two_ticks(ingest_db)
        cmdr = await _cmdr(ingest_db)

        await _observe(ingest_db, faction_id=home_id, influence=0.40, at=BASE)
        await _observe(
            ingest_db,
            faction_id=home_id,
            influence=0.43,
            at=BASE + timedelta(days=1, minutes=30),
        )
        await _activity(
            ingest_db, cmdr_id=cmdr.id, tick_id=second.id, beneficiary_id=home_id
        )
        await ingest_db.flush()
        await resolver.resolve_tick(ingest_db, first)
        await resolver.resolve_tick(ingest_db, second)

        before = await attribute_tick(ingest_db, second)
        assert before.cells_with_activity == 1

        cmdr.quarantined_at = datetime.now(UTC)
        await ingest_db.flush()
        after = await attribute_tick(ingest_db, second)

        assert after.cells_with_activity == 0
        row = (
            await ingest_db.execute(
                select(Attribution).where(Attribution.tick_id == second.id)
            )
        ).scalar_one()
        assert float(row.explained_score) == 0.0
        # The whole movement is now unaccounted for, which is the honest
        # answer once the only evidence is under suspicion.
        assert row.residual is not None
        assert row.observed_delta is not None
        assert float(row.residual) == pytest.approx(float(row.observed_delta), abs=1e-9)

    async def test_the_activity_rows_are_not_deleted(
        self, ingest_db: AsyncSession
    ) -> None:
        """Quarantine excludes from the model; it does not destroy provenance.

        `AS-14` and `D-15`: removing data is invalidation of a source, and
        this is not that.
        """
        home_id, _ = await _seed(ingest_db)
        _first, second = await _two_ticks(ingest_db)
        cmdr = await _cmdr(ingest_db)
        await _activity(
            ingest_db, cmdr_id=cmdr.id, tick_id=second.id, beneficiary_id=home_id
        )
        cmdr.quarantined_at = datetime.now(UTC)
        await ingest_db.flush()
        await attribute_tick(ingest_db, second)

        remaining = (
            await ingest_db.execute(select(Activity).where(Activity.cmdr_id == cmdr.id))
        ).scalars().all()
        assert len(remaining) == 1


class TestRecomputation:
    """A rollup that cannot be recomputed safely is not a rollup."""

    async def test_attributing_twice_changes_nothing(
        self, ingest_db: AsyncSession
    ) -> None:
        home_id, _ = await _seed(ingest_db)
        first, second = await _two_ticks(ingest_db)
        cmdr = await _cmdr(ingest_db)
        await _observe(ingest_db, faction_id=home_id, influence=0.40, at=BASE)
        await _observe(
            ingest_db,
            faction_id=home_id,
            influence=0.41,
            at=BASE + timedelta(days=1, minutes=30),
        )
        await _activity(
            ingest_db, cmdr_id=cmdr.id, tick_id=second.id, beneficiary_id=home_id
        )
        await ingest_db.flush()
        await resolver.resolve_tick(ingest_db, first)
        await resolver.resolve_tick(ingest_db, second)

        once = await attribute_tick(ingest_db, second)
        twice = await attribute_tick(ingest_db, second)
        assert once == twice

        rows = (
            await ingest_db.execute(
                select(Attribution).where(Attribution.tick_id == second.id)
            )
        ).scalars().all()
        assert len(rows) == 1

class TestInvalidationRerollsTheTick:
    """`FR-ING-16`: "derived rows tracing to it are removed **and affected
    ticks re-rolled**".

    The re-roll is the half with teeth. Deleting a file's activity rows
    without recomputing attribution would leave the panel showing an
    explained score built from actions that no longer exist - a number with
    no rows behind it, which is worse than a stale one because nothing on the
    screen admits it.
    """

    async def test_attribution_is_recomputed_without_the_invalidated_activity(
        self, db: AsyncSession
    ) -> None:
        home, _rival = await _seed(db)
        first, second = await _two_ticks(db)
        cmdr = await _cmdr(db)

        # A delta for the second tick to explain.
        await _observe(db, faction_id=home, influence=0.40, at=BASE + timedelta(minutes=5))
        await _observe(
            db, faction_id=home, influence=0.45, at=BASE + timedelta(days=1, minutes=5)
        )

        journal_file = JournalFile(
            filename="reroll.log",
            sha256="f" * 64,
            size_bytes=1,
            source=JournalSource.upload,
            status=JournalFileStatus.done,
            cmdr_id=cmdr.id,
        )
        db.add(journal_file)
        await db.flush()

        activity = await _activity(db, cmdr_id=cmdr.id, tick_id=second.id, beneficiary_id=home)
        activity.journal_file_id = journal_file.id
        await db.flush()

        await resolver.resolve_tick(db, first)
        await resolver.resolve_tick(db, second)
        await attribute_tick(db, second)
        # Flush, never commit. The `db` fixture truncates only the Phase 1
        # tables, so the rest of this file relies on an uncommitted
        # transaction being discarded at teardown; a commit here leaves ticks
        # behind and the next run trips the non-overlapping-window exclusion
        # constraint, which reads as unrelated flakiness.
        await db.flush()

        explained = (
            await db.execute(
                select(Attribution.explained_score).where(
                    Attribution.tick_id == second.id, Attribution.faction_id == home
                )
            )
        ).scalar_one()
        assert explained > 0, "the activity must be explaining something first"

        admin = await make_user(db, "reroll-admin@example.test", is_global_admin=True)
        outcome = await invalidate_journal_file(
            db,
            journal_file=journal_file,
            actor_user_id=admin.id,
            reason="invalidated after the fact",
        )
        await db.flush()

        assert outcome.activities_deleted == 1
        assert outcome.ticks_rerolled >= 1

        # The cell survives - the faction still moved - but nothing explains
        # it any more, so the whole delta is residual.
        row = (
            await db.execute(
                select(Attribution).where(
                    Attribution.tick_id == second.id, Attribution.faction_id == home
                )
            )
        ).scalar_one()
        assert row.explained_score == 0
        assert row.activity_count == 0

