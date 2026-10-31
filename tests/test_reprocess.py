"""Rebuilding derived rows from retained raw events.

Covers two Phase 9 acceptance bullets (`FR-ING-14`):

- "A parser change plus reprocess rebuilds derived rows from retained raw
  events, with `parser_version` bumped."
- the reprocessability half of "Purging raw events records the boundary and
  the UI marks pre-boundary periods non-reprocessable".

The parser change is simulated by patching `PARSER_VERSION` where derivation
reads it, which is the only honest way to assert the bullet without
committing a real parser change to prove a test: what matters is that the
rebuilt rows carry the *current* version rather than the one they were first
written with.

Requires a real Postgres — marked `db`.
"""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.ingest import partitions, reprocess
from edbgs.models.audit import AuditLog
from edbgs.models.bgs import Activity
from edbgs.models.galaxy import PresenceObservation
from edbgs.models.ingest import RawEvent, RetentionPurge
from identity_fixtures import csrf_from, make_user, sign_in
from ingest_fixtures import corpus, ingest, make_squadron

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

PRESENCE_JOURNAL = "Journal.2026-03-07T094822.01.log"
# The corpus file above is March 2026, so that is the month under test.
MONTH = datetime(2026, 3, 1, tzinfo=UTC)


async def _ingest_presence_journal(session: AsyncSession) -> None:
    journal = corpus(PRESENCE_JOURNAL)
    await make_squadron(session, monitors=journal.systems)
    await ingest(session, journal)


class TestPeriods:
    async def test_a_month_with_raw_events_is_listed_and_reprocessable(
        self, ingest_db: AsyncSession
    ) -> None:
        await ingest_db.execute(delete(RetentionPurge))
        await ingest_db.commit()
        await _ingest_presence_journal(ingest_db)

        found = await reprocess.periods(ingest_db)
        months = {period.month: period for period in found}

        assert MONTH in months
        assert months[MONTH].raw_events > 0
        assert months[MONTH].reprocessable is True
        assert months[MONTH].reason is None

    async def test_nothing_purged_means_every_period_is_reachable(
        self, ingest_db: AsyncSession
    ) -> None:
        """A None boundary is not a boundary at the beginning of time."""
        await ingest_db.execute(delete(RetentionPurge))
        await ingest_db.commit()
        await _ingest_presence_journal(ingest_db)

        assert all(period.reprocessable for period in await reprocess.periods(ingest_db))

    async def test_a_purged_period_is_marked_non_reprocessable_with_a_reason(
        self, ingest_db: AsyncSession
    ) -> None:
        """The UI half of the acceptance bullet: the period is still listed —
        its derived rows are still real — but it is marked and says why."""
        await ingest_db.execute(delete(RetentionPurge))
        await ingest_db.commit()
        await _ingest_presence_journal(ingest_db)

        # A boundary after the data's own month, without touching the
        # partition: the rows stay queryable so the test can assert the
        # *marking* rather than the deletion.
        ingest_db.add(
            RetentionPurge(
                executed_at=datetime(2026, 10, 1, tzinfo=UTC),
                retention_days=180,
                boundary=datetime(2026, 6, 1, tzinfo=UTC),
                partitions_dropped=["raw_event_2026_03"],
                rows_dropped=0,
            )
        )
        await ingest_db.commit()

        months = {p.month: p for p in await reprocess.periods(ingest_db)}
        marked = months[MONTH]
        assert marked.reprocessable is False
        assert marked.reason is not None
        assert "purged" in marked.reason


class TestReprocessing:
    async def test_it_rebuilds_the_same_rows_when_nothing_changed(
        self, ingest_db: AsyncSession
    ) -> None:
        """The baseline the parser-change test depends on: a reprocess with
        an unchanged parser is a no-op in effect, not in action."""
        await ingest_db.execute(delete(RetentionPurge))
        await ingest_db.commit()
        await _ingest_presence_journal(ingest_db)

        before = await _presence_fingerprint(ingest_db)
        assert before, "the fixture must produce presences for this to mean anything"

        outcome = await reprocess.reprocess_month(ingest_db, month=MONTH)

        assert outcome.ran
        assert outcome.raw_events_read > 0
        assert await _presence_fingerprint(ingest_db) == before

    async def test_a_parser_change_plus_reprocess_bumps_the_version(
        self, ingest_db: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The acceptance bullet, stated as it is written."""
        await ingest_db.execute(delete(RetentionPurge))
        await ingest_db.commit()
        await _ingest_presence_journal(ingest_db)

        original = (
            await ingest_db.execute(select(PresenceObservation.parser_version).limit(1))
        ).scalar_one()

        # The parser change. Patched where derivation reads it, so the
        # rebuilt rows are stamped with the new version.
        bumped = original + 1
        monkeypatch.setattr("edbgs.ingest.derive.PARSER_VERSION", bumped)

        outcome = await reprocess.reprocess_month(ingest_db, month=MONTH)
        assert outcome.ran

        versions = set(
            (await ingest_db.execute(select(PresenceObservation.parser_version))).scalars()
        )
        assert versions == {bumped}, f"expected every row rebuilt at {bumped}, got {versions}"

    async def test_it_refuses_a_period_behind_the_purge_boundary(
        self, ingest_db: AsyncSession
    ) -> None:
        """Refused whole, not partially applied: deleting rows that cannot be
        rebuilt would make a parser improvement into data loss."""
        await ingest_db.execute(delete(RetentionPurge))
        await ingest_db.commit()
        await _ingest_presence_journal(ingest_db)

        before = await _presence_fingerprint(ingest_db)
        ingest_db.add(
            RetentionPurge(
                executed_at=datetime(2026, 10, 1, tzinfo=UTC),
                retention_days=180,
                boundary=datetime(2026, 6, 1, tzinfo=UTC),
                partitions_dropped=[],
                rows_dropped=0,
            )
        )
        await ingest_db.commit()

        outcome = await reprocess.reprocess_month(ingest_db, month=MONTH)

        assert not outcome.ran
        assert outcome.refused is not None
        assert "purged" in outcome.refused
        # Nothing deleted, nothing rebuilt.
        assert outcome.activities_deleted == 0
        assert outcome.presences_deleted == 0
        assert await _presence_fingerprint(ingest_db) == before

    async def test_a_month_with_no_raw_events_is_a_harmless_no_op(
        self, ingest_db: AsyncSession
    ) -> None:
        await ingest_db.execute(delete(RetentionPurge))
        await ingest_db.commit()

        outcome = await reprocess.reprocess_month(
            ingest_db, month=datetime(2019, 2, 1, tzinfo=UTC)
        )

        assert outcome.ran
        assert outcome.raw_events_read == 0
        assert outcome.presences_deleted == 0

    async def test_it_does_not_touch_another_months_rows(
        self, ingest_db: AsyncSession
    ) -> None:
        """Scoped by `raw_event_id` for exactly this reason: a journal file
        can straddle a month boundary, and deleting by file would reach
        outside the period being rebuilt."""
        await ingest_db.execute(delete(RetentionPurge))
        await ingest_db.commit()
        await _ingest_presence_journal(ingest_db)

        before = await _presence_fingerprint(ingest_db)

        # A month with no data of its own; the real month must survive it.
        await partitions.ensure_partition(ingest_db, datetime(2026, 9, 9, tzinfo=UTC))
        await ingest_db.commit()
        outcome = await reprocess.reprocess_month(
            ingest_db, month=datetime(2026, 9, 1, tzinfo=UTC)
        )

        assert outcome.ran
        assert outcome.raw_events_read == 0
        assert await _presence_fingerprint(ingest_db) == before

    async def test_it_is_idempotent(self, ingest_db: AsyncSession) -> None:
        """Two reprocesses in a row leave the same rows, not doubled ones —
        the property mission effects already rewrite rather than append for."""
        await ingest_db.execute(delete(RetentionPurge))
        await ingest_db.commit()
        await _ingest_presence_journal(ingest_db)

        await reprocess.reprocess_month(ingest_db, month=MONTH)
        once = await _presence_fingerprint(ingest_db)
        once_activities = await _count(ingest_db, Activity)

        await reprocess.reprocess_month(ingest_db, month=MONTH)

        assert await _presence_fingerprint(ingest_db) == once
        assert await _count(ingest_db, Activity) == once_activities

    async def test_an_invalidated_raw_event_is_not_rebuilt(
        self, ingest_db: AsyncSession
    ) -> None:
        """`FR-ING-16` must survive a reprocess: invalidated rows stay out,
        or reprocessing would resurrect exactly what invalidation removed."""
        await ingest_db.execute(delete(RetentionPurge))
        await ingest_db.commit()
        await _ingest_presence_journal(ingest_db)

        await ingest_db.execute(update(RawEvent).values(is_invalid=True))
        await ingest_db.commit()

        outcome = await reprocess.reprocess_month(ingest_db, month=MONTH)

        # Nothing readable, so nothing rebuilt - and nothing deleted either,
        # because the delete is scoped to the ids the read returned.
        assert outcome.ran
        assert outcome.raw_events_read == 0
        assert outcome.presences_deleted == 0
        assert outcome.presences_written == 0


class TestTheAdminPage:
    """The UI half of "the UI marks pre-boundary periods non-reprocessable"."""

    async def test_it_needs_an_admin(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        pilot = await make_user(ingest_db, "pilot@example.test")
        await sign_in(client, pilot.email)
        # 404, not 403: admin routes hide their own existence from a
        # non-admin, as `test_identity_flows.py` asserts for the others.
        assert (await client.get("/admin/reprocess")).status_code == 404

    async def test_it_lists_a_rebuildable_period_with_a_control(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        await ingest_db.execute(delete(RetentionPurge))
        await ingest_db.commit()
        await _ingest_presence_journal(ingest_db)
        admin = await make_user(ingest_db, "admin@example.test", is_global_admin=True)
        await sign_in(client, admin.email)

        response = await client.get("/admin/reprocess")
        assert response.status_code == 200
        assert "March 2026" in response.text
        assert "/admin/reprocess/2026-03" in response.text
        assert "No raw events have been purged" in response.text

    async def test_a_purged_period_is_marked_and_offers_no_control(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """Marked with its reason, and the Rebuild button is absent rather
        than present-and-broken."""
        await ingest_db.execute(delete(RetentionPurge))
        await ingest_db.commit()
        await _ingest_presence_journal(ingest_db)
        ingest_db.add(
            RetentionPurge(
                executed_at=datetime(2026, 10, 1, tzinfo=UTC),
                retention_days=180,
                boundary=datetime(2026, 6, 1, tzinfo=UTC),
                partitions_dropped=["raw_event_2026_03"],
                rows_dropped=0,
            )
        )
        await ingest_db.commit()
        admin = await make_user(ingest_db, "admin@example.test", is_global_admin=True)
        await sign_in(client, admin.email)

        response = await client.get("/admin/reprocess")
        assert response.status_code == 200
        assert "not reprocessable" in response.text
        assert "were purged" in response.text
        assert "/admin/reprocess/2026-03" not in response.text

    async def test_posting_a_purged_period_changes_nothing(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """The refusal is enforced server-side, not only by a hidden button."""
        await ingest_db.execute(delete(RetentionPurge))
        await ingest_db.commit()
        await _ingest_presence_journal(ingest_db)
        before = await _presence_fingerprint(ingest_db)
        ingest_db.add(
            RetentionPurge(
                executed_at=datetime(2026, 10, 1, tzinfo=UTC),
                retention_days=180,
                boundary=datetime(2026, 6, 1, tzinfo=UTC),
                partitions_dropped=[],
                rows_dropped=0,
            )
        )
        await ingest_db.commit()
        admin = await make_user(ingest_db, "admin@example.test", is_global_admin=True)
        await sign_in(client, admin.email)

        page = await client.get("/admin/reprocess")
        response = await client.post(
            "/admin/reprocess/2026-03", data={"csrf_token": csrf_from(page.text)}
        )

        assert response.status_code == 303
        assert await _presence_fingerprint(ingest_db) == before

    async def test_a_rebuild_is_audited(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        await ingest_db.execute(delete(RetentionPurge))
        await ingest_db.commit()
        await _ingest_presence_journal(ingest_db)
        admin = await make_user(ingest_db, "admin@example.test", is_global_admin=True)
        await sign_in(client, admin.email)

        page = await client.get("/admin/reprocess")
        response = await client.post(
            "/admin/reprocess/2026-03", data={"csrf_token": csrf_from(page.text)}
        )
        assert response.status_code == 303

        entries = (
            await ingest_db.execute(
                select(AuditLog).where(AuditLog.action == "period.reprocessed")
            )
        ).scalars().all()
        assert len(entries) == 1
        assert entries[0].actor_user_id == admin.id
        assert entries[0].target_id == "2026-03"

    async def test_a_nonsense_period_is_rejected_not_crashed(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        admin = await make_user(ingest_db, "admin@example.test", is_global_admin=True)
        await sign_in(client, admin.email)

        page = await client.get("/admin/reprocess")
        response = await client.post(
            "/admin/reprocess/not-a-month", data={"csrf_token": csrf_from(page.text)}
        )
        assert response.status_code == 303


async def _presence_fingerprint(session: AsyncSession) -> set[tuple[int, int, float]]:
    """Presences as comparable tuples, so "rebuilt identically" is assertable."""
    rows = (
        await session.execute(
            select(
                PresenceObservation.system_address,
                PresenceObservation.faction_id,
                PresenceObservation.influence,
            )
        )
    ).all()
    return {(int(a), int(b), float(c)) for a, b, c in rows if c is not None}


async def _count(session: AsyncSession, model: type[Activity] | type[PresenceObservation]) -> int:
    return int(
        (await session.execute(select(func.count()).select_from(model))).scalar_one()
    )
