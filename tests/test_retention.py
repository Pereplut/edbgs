"""Raw-event retention purge by partition drop.

Covers Phase 9's first acceptance bullet — "Purging raw events records the
boundary and the UI marks pre-boundary periods non-reprocessable" — for the
purge and boundary half (`FR-ING-12`, `OQ-05`).

The decision rule is tested as a pure function first, because it is the part
that is both easy to get subtly wrong and impossible to undo: a partition
dropped one month early is raw data that no longer exists anywhere. The
arithmetic is therefore written out as a table here rather than asserted
against whatever `plan_purge` happens to return.

`TestAgainstPostgres` is marked `db`; the rule tests need no services.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.ingest import partitions
from edbgs.ingest.retention import (
    PurgeOutcome,
    current_boundary,
    cutoff_for,
    partition_start,
    plan_purge,
    purge_raw_events,
)
from edbgs.models.ingest import RetentionPurge

# A fixed "now" so the table below states dates rather than offsets.
NOW = datetime(2026, 10, 31, 12, 0, tzinfo=UTC)
# 180 days before NOW is 2026-05-04. So:
#   raw_event_2026_05 covers [2026-05-01, 2026-06-01) and straddles it -> kept
#   raw_event_2026_04 covers [2026-04-01, 2026-05-01), ends 2026-05-01 <= cutoff -> dropped
CUTOFF = datetime(2026, 5, 4, 12, 0, tzinfo=UTC)


class TestTheCutoff:
    def test_the_cutoff_is_now_minus_the_window(self) -> None:
        assert cutoff_for(180, now=NOW) == CUTOFF

    def test_a_naive_now_is_not_accepted_silently(self) -> None:
        """Domain rule 2: a naive datetime reaching this arithmetic is a bug."""
        with pytest.raises(TypeError):
            # Deliberately naive - the refusal is what is under test.
            cutoff_for(180, now=datetime(2026, 10, 31, 12, 0))


class TestPartitionStart:
    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("raw_event_2026_01", datetime(2026, 1, 1, tzinfo=UTC)),
            ("raw_event_2025_12", datetime(2025, 12, 1, tzinfo=UTC)),
        ],
    )
    def test_it_reads_our_own_names(self, name: str, expected: datetime) -> None:
        assert partition_start(name) == expected

    @pytest.mark.parametrize(
        "name",
        [
            "raw_event",  # the parent itself
            "raw_event_archive",  # someone's manual archive
            "raw_event_2026_13",  # not a month
            "raw_event_2026",  # no month
            "other_table_2026_01",  # not ours
        ],
    )
    def test_anything_else_is_not_ours_to_drop(self, name: str) -> None:
        """A name we did not generate is left alone rather than guessed at."""
        assert partition_start(name) is None


class TestThePlan:
    """The arithmetic, written out rather than derived from the code."""

    def test_a_partition_entirely_before_the_cutoff_is_dropped(self) -> None:
        dropped, _ = plan_purge(
            ["raw_event_2026_04"], retention_days=180, now=NOW
        )
        assert dropped == ["raw_event_2026_04"]

    def test_a_partition_straddling_the_cutoff_is_kept_whole(self) -> None:
        """2026-05 holds rows both sides of 2026-05-04; trimming it would be
        the mass delete the partitioning exists to avoid."""
        dropped, boundary = plan_purge(
            ["raw_event_2026_05"], retention_days=180, now=NOW
        )
        assert dropped == []
        assert boundary == datetime(2026, 5, 1, tzinfo=UTC)

    def test_the_boundary_is_the_oldest_survivor_not_the_cutoff(self) -> None:
        """The headline consequence of `OQ-05`: the real boundary is up to a
        month older than `now - 180 days`, and saying otherwise would claim
        we lost data we still hold."""
        _, boundary = plan_purge(
            ["raw_event_2026_03", "raw_event_2026_04", "raw_event_2026_05", "raw_event_2026_06"],
            retention_days=180,
            now=NOW,
        )
        assert boundary == datetime(2026, 5, 1, tzinfo=UTC)
        assert boundary < CUTOFF

    def test_it_drops_every_eligible_month_oldest_first(self) -> None:
        dropped, _ = plan_purge(
            ["raw_event_2026_06", "raw_event_2026_01", "raw_event_2026_04", "raw_event_2025_11"],
            retention_days=180,
            now=NOW,
        )
        assert dropped == [
            "raw_event_2025_11",
            "raw_event_2026_01",
            "raw_event_2026_04",
        ]

    def test_with_nothing_retained_the_boundary_is_the_cutoff(self) -> None:
        """Holding no raw events at all, an earlier boundary would understate
        the loss."""
        dropped, boundary = plan_purge(
            ["raw_event_2026_01"], retention_days=180, now=NOW
        )
        assert dropped == ["raw_event_2026_01"]
        assert boundary == CUTOFF

    def test_an_empty_database_has_a_boundary_and_drops_nothing(self) -> None:
        dropped, boundary = plan_purge([], retention_days=180, now=NOW)
        assert dropped == []
        assert boundary == CUTOFF

    def test_foreign_partitions_are_neither_dropped_nor_counted(self) -> None:
        dropped, boundary = plan_purge(
            ["raw_event_archive", "raw_event_2026_04", "raw_event_2026_05"],
            retention_days=180,
            now=NOW,
        )
        assert dropped == ["raw_event_2026_04"]
        assert boundary == datetime(2026, 5, 1, tzinfo=UTC)

    def test_a_longer_window_drops_less(self) -> None:
        months = ["raw_event_2026_01", "raw_event_2026_04", "raw_event_2026_09"]
        short, _ = plan_purge(months, retention_days=180, now=NOW)
        long, _ = plan_purge(months, retention_days=3650, now=NOW)
        assert short == ["raw_event_2026_01", "raw_event_2026_04"]
        assert long == []



# The DB tests work in 1998/1999 so they cannot touch a partition the rest of
# the suite wrote into. 180 days before 1999-07-01 is 1999-01-02, so:
#   raw_event_1998_12 ends 1999-01-01 <= cutoff -> dropped
#   raw_event_1999_01 straddles the cutoff      -> kept, and is the boundary
ANCIENT_NOW = datetime(1999, 7, 1, tzinfo=UTC)
OLD = "raw_event_1998_12"
KEPT = "raw_event_1999_01"


@pytest.fixture
async def ancient_partitions(ingest_db: AsyncSession) -> AsyncIterator[None]:
    """The two 1990s partitions, removed again afterwards.

    Cleaned up on the way out as well as in, so a purge test leaves the
    database exactly as it found it and cannot change what a later test's
    `current_boundary` or partition list sees.
    """
    for name in (OLD, KEPT):
        await ingest_db.execute(text(f'DROP TABLE IF EXISTS "{name}"'))
    await ingest_db.execute(delete(RetentionPurge))
    for month in (datetime(1998, 12, 9, tzinfo=UTC), datetime(1999, 1, 9, tzinfo=UTC)):
        await partitions.ensure_partition(ingest_db, month)
    await ingest_db.commit()
    try:
        yield
    finally:
        for name in (OLD, KEPT):
            await ingest_db.execute(text(f'DROP TABLE IF EXISTS "{name}"'))
        await ingest_db.execute(delete(RetentionPurge))
        await ingest_db.commit()


@pytest.mark.db
@pytest.mark.asyncio
class TestAgainstPostgres:
    """Against a real Postgres, in a month no other test can reach.

    `purge_raw_events` necessarily considers *every* partition of
    `raw_event`, so a test that purges with a present-day `now` would drop
    the partitions the rest of the suite's fixtures wrote into - and pass,
    while quietly destroying another test's data. These tests therefore
    invent a 1998/1999 window: the cutoff lands in January 1999, so the only
    eligible partition is the ancient one they created themselves and every
    real partition is far on the retained side.
    """

    async def test_nothing_purged_means_no_boundary_at_all(
        self, ingest_db: AsyncSession
    ) -> None:
        """None, not "the beginning of time" - every raw event we ever stored
        is still there, so nothing is out of reprocessing reach."""
        assert await current_boundary(ingest_db) is None

    async def test_it_drops_the_partition_and_records_the_boundary(
        self, ingest_db: AsyncSession, ancient_partitions: None
    ) -> None:
        outcome = await purge_raw_events(
            ingest_db, retention_days=180, now=ANCIENT_NOW
        )

        assert outcome.partitions_dropped == [OLD]
        assert outcome.boundary == datetime(1999, 1, 1, tzinfo=UTC)

        remaining = await partitions.list_partitions(ingest_db)
        assert OLD not in remaining
        assert KEPT in remaining
        assert await current_boundary(ingest_db) == datetime(1999, 1, 1, tzinfo=UTC)

    async def test_it_leaves_todays_partitions_alone(
        self, ingest_db: AsyncSession, ancient_partitions: None
    ) -> None:
        """The guard the rest of this class depends on, asserted rather than
        assumed: a current partition is nowhere near the 1999 cutoff."""
        await partitions.ensure_partition(ingest_db, datetime(2026, 10, 9, tzinfo=UTC))
        await ingest_db.commit()

        outcome = await purge_raw_events(
            ingest_db, retention_days=180, now=ANCIENT_NOW
        )

        assert outcome.partitions_dropped == [OLD]
        assert "raw_event_2026_10" in await partitions.list_partitions(ingest_db)

    async def test_the_audit_row_says_who_and_how_many(
        self, ingest_db: AsyncSession, ancient_partitions: None
    ) -> None:
        await purge_raw_events(
            ingest_db, retention_days=180, now=ANCIENT_NOW, executed_by=None
        )

        row = (
            await ingest_db.execute(
                select(RetentionPurge).order_by(RetentionPurge.id.desc()).limit(1)
            )
        ).scalar_one()
        assert row.retention_days == 180
        assert row.partitions_dropped == [OLD]
        assert row.rows_dropped == 0
        # Null marks the scheduled run rather than an admin action.
        assert row.executed_by is None

    async def test_a_second_run_drops_nothing_and_still_records(
        self, ingest_db: AsyncSession, ancient_partitions: None
    ) -> None:
        """Idempotent: "we ran and there was nothing to do" is the normal case
        and must stay distinguishable from "we never ran"."""
        first = await purge_raw_events(ingest_db, retention_days=180, now=ANCIENT_NOW)
        second = await purge_raw_events(ingest_db, retention_days=180, now=ANCIENT_NOW)

        assert first.partitions_dropped == [OLD]
        assert second.partitions_dropped == []
        assert second.boundary == first.boundary

        count = (
            await ingest_db.execute(select(func.count()).select_from(RetentionPurge))
        ).scalar_one()
        assert count == 2

    async def test_a_dry_run_destroys_nothing(
        self, ingest_db: AsyncSession, ancient_partitions: None
    ) -> None:
        outcome = await purge_raw_events(
            ingest_db, retention_days=180, now=ANCIENT_NOW, dry_run=True
        )

        assert isinstance(outcome, PurgeOutcome)
        assert outcome.partitions_dropped == [OLD]
        assert OLD in await partitions.list_partitions(ingest_db)
        assert await current_boundary(ingest_db) is None

    async def test_the_parent_table_is_never_dropped(
        self, ingest_db: AsyncSession, ancient_partitions: None
    ) -> None:
        """A bug that dropped `raw_event` itself would take every partition
        with it and still pass a "the old one is gone" assertion."""
        await purge_raw_events(ingest_db, retention_days=180, now=ANCIENT_NOW)
        exists = (
            await ingest_db.execute(
                text("SELECT count(*) FROM pg_class WHERE relname = :name"),
                {"name": "raw_event"},
            )
        ).scalar_one()
        assert exists == 1
