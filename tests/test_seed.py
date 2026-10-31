"""The synthetic development dataset (`NFR-OPS-07`).

Phase 9's criterion is "`make seed` produces a usable local dataset from
empty in one command", and **usable** is the part worth testing. Non-empty
tables are easy; what makes the dataset usable is that the pages have numbers
to show, which means `presence_tick` and `attribution` must come out
populated.

That is not hypothetical. The first version of this seed wrote 36
observations and resolved **zero** cells, reporting success the whole way,
because it stamped every observation just after its tick's window closed and
`resolve_tick` selects `window_start <= observed_at < window_end`. The seed
ran the real resolver, which is the only reason the hole was visible at all —
had it written `presence_tick` rows itself, the dataset would have looked
complete and meant nothing. `test_the_dataset_is_derived_not_asserted` is
that bug's regression test.

Requires a real Postgres — marked `db`.
"""

from __future__ import annotations

import pytest
from seed import SEED_EMAIL, SYSTEMS, is_empty, seed, wipe
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.models.bgs import Activity, Attribution, PresenceTick, Tick
from edbgs.models.galaxy import (
    Faction,
    MonitoredSystem,
    StarSystem,
)
from edbgs.models.identity import User
from edbgs.models.tenancy import Membership, Squadron

pytestmark = [pytest.mark.db, pytest.mark.asyncio]


async def _count(session: AsyncSession, model: type[object]) -> int:
    return int(
        (await session.execute(select(func.count()).select_from(model))).scalar_one()
    )


class TestEmptinessCheck:
    async def test_a_migrated_but_unused_database_counts_as_empty(
        self, db: AsyncSession
    ) -> None:
        """`alembic_version` is always populated, so it must not count."""
        await wipe(db)
        assert await is_empty(db) is True

    async def test_a_seeded_database_is_not_empty(self, db: AsyncSession) -> None:
        await wipe(db)
        await seed(db)
        assert await is_empty(db) is False


class TestWhatItWrites:
    async def test_it_writes_the_squadron_systems_and_factions(
        self, db: AsyncSession
    ) -> None:
        """`NFR-OPS-07` names these four things explicitly."""
        await wipe(db)
        await seed(db)

        assert await _count(db, Squadron) == 1
        assert await _count(db, StarSystem) == len(SYSTEMS)
        assert await _count(db, Faction) == 3
        assert await _count(db, Tick) >= 2, "'several ticks'"

    async def test_the_admin_can_be_signed_in_as(self, db: AsyncSession) -> None:
        """A dataset you cannot log into is not usable."""
        await wipe(db)
        await seed(db)

        user = (
            await db.execute(select(User).where(User.email == SEED_EMAIL))
        ).scalar_one()
        assert user.is_global_admin
        assert user.is_active
        # Acknowledged, or `/upload` refuses the account (`NFR-PRIV-04`).
        assert user.privacy_notice_accepted_at is not None
        assert await _count(db, Membership) == 1

    async def test_every_system_is_monitored(self, db: AsyncSession) -> None:
        """An unmonitored system is filtered out of ingestion, so a seeded
        system nobody monitors would be invisible to most of the app."""
        await wipe(db)
        await seed(db)
        assert await _count(db, MonitoredSystem) == len(SYSTEMS)

    async def test_the_system_addresses_cannot_collide_with_real_ones(self) -> None:
        """Seeded rows stay identifiable: a real `SystemAddress` never falls
        in this band, so a seeded system can never be mistaken for ingested
        data (domain rule 1 — the address is the key, names are display)."""
        assert all(s.address >= 9_000_000_000_000 for s in SYSTEMS)


class TestItIsUsable:
    async def test_the_dataset_is_derived_not_asserted(
        self, db: AsyncSession
    ) -> None:
        """The regression test for the bug described in this module's
        docstring: observations that resolve to nothing.

        `presence_tick` is written only by the real resolver, so a non-zero
        count here proves the observations actually land inside tick windows.
        """
        await wipe(db)
        counts = await seed(db)

        assert counts["observations"] > 0
        assert counts["presence_tick_cells"] > 0, (
            "observations resolved to no cells — they are probably outside "
            "every tick window"
        )
        assert await _count(db, PresenceTick) == counts["presence_tick_cells"]

    async def test_there_are_influence_deltas_to_render(
        self, db: AsyncSession
    ) -> None:
        """A tick-over-tick delta is the headline number on the BGS pages. A
        seed where every faction holds steady renders a table of zeroes."""
        await wipe(db)
        await seed(db)

        nonzero = int(
            (
                await db.execute(
                    select(func.count()).where(
                        PresenceTick.influence_delta.is_not(None),
                        PresenceTick.influence_delta != 0,
                    )
                )
            ).scalar_one()
        )
        assert nonzero > 0

    async def test_attribution_shows_both_explained_and_unaccounted_cells(
        self, db: AsyncSession
    ) -> None:
        """Both cases are worth being able to look at locally: a cell with
        activity behind it, and one whose whole delta is residual
        (06-PLAN.md Phase 6).
        """
        await wipe(db)
        await seed(db)

        assert await _count(db, Activity) > 0
        explained = int(
            (
                await db.execute(
                    select(func.count()).where(Attribution.explained_score > 0)
                )
            ).scalar_one()
        )
        unaccounted = int(
            (
                await db.execute(
                    select(func.count()).where(Attribution.activity_count == 0)
                )
            ).scalar_one()
        )
        assert explained > 0, "no cell has activity explaining it"
        assert unaccounted > 0, "no cell shows an unaccounted delta"


class TestItIsRepeatable:
    async def test_wipe_then_seed_twice_converges(self, db: AsyncSession) -> None:
        """What `make reseed` does. The unique email alone would break a
        second seed without the wipe, which is why `--force` truncates rather
        than merely bypassing the emptiness check.
        """
        await wipe(db)
        first = await seed(db)
        await wipe(db)
        second = await seed(db)
        assert first == second

    async def test_wipe_leaves_the_migration_version_alone(
        self, db: AsyncSession
    ) -> None:
        """Emptying data is not un-migrating: dropping the version row would
        make the database claim it had never been migrated."""
        await wipe(db)
        version = (
            await db.execute(text("select count(*) from alembic_version"))
        ).scalar_one()
        assert int(version) == 1
