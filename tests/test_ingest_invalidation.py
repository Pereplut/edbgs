"""Invalidating a source, and the upload surface that feeds it.

Covers the last Phase 2 acceptance bullet — "Invalidating a file removes its
derived rows and leaves the `journal_file` record with reason and actor;
re-uploading the same file does not resurrect the data" (`FR-ING-16`,
`D-15`, `AS-14`) — plus the parts of the upload path that are about
authority rather than parsing: the privacy gate on `/upload` (`NFR-PRIV-04`)
and the monitoring list the Stage 5 filter reads (`FR-MON-03/05`).

Requires a real Postgres — marked `db`.
"""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.ingest.invalidation import invalidate_journal_file, quarantine_cmdr, release_cmdr
from edbgs.models.audit import AuditLog
from edbgs.models.bgs import Activity
from edbgs.models.galaxy import MonitoredSystem, PresenceObservation
from edbgs.models.identity import Cmdr, UserCmdr
from edbgs.models.ingest import JournalFile, RawEvent
from edbgs.models.tenancy import Membership
from identity_fixtures import csrf_from, make_user, post_form, sign_in
from ingest_fixtures import SYNTHETIC_SYSTEM, corpus, ingest, make_squadron, synthetic

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

PRESENCE_JOURNAL = "Journal.2026-03-07T094822.01.log"
# The same file: it carries a `MissionAccepted` and market buys, so it
# produces `activity` rows as well as presences. Named separately because the
# activity test is about those rows, and a later fixture change should break
# the right assertion.
ACTIVITY_JOURNAL = PRESENCE_JOURNAL


class TestInvalidation:
    async def test_invalidating_removes_derived_rows_and_keeps_the_record(
        self, ingest_db: AsyncSession
    ) -> None:
        journal = corpus(PRESENCE_JOURNAL)
        await make_squadron(ingest_db, monitors=journal.systems)
        admin = await make_user(ingest_db, "admin@example.test", is_global_admin=True)
        result = await ingest(ingest_db, journal)
        assert result.presences_written > 0

        journal_file = (await ingest_db.execute(select(JournalFile))).scalar_one()
        outcome = await invalidate_journal_file(
            ingest_db,
            journal_file=journal_file,
            actor_user_id=admin.id,
            reason="uploaded from someone else's machine",
        )
        await ingest_db.commit()

        assert outcome.presences_deleted == result.presences_written
        assert outcome.raw_events_invalidated == result.events_stored

        # Derived rows are gone.
        assert (
            await ingest_db.execute(select(func.count()).select_from(PresenceObservation))
        ).scalar_one() == 0

        # The file record survives, with actor and reason (`FR-ING-16`).
        await ingest_db.refresh(journal_file)
        assert journal_file.invalidated_at is not None
        assert journal_file.invalidated_by == admin.id
        assert journal_file.invalidation_reason == "uploaded from someone else's machine"

        # Raw events are marked, never deleted (`AS-14`) — the record of what
        # was removed has to survive the removal.
        invalid = (
            await ingest_db.execute(
                select(func.count()).select_from(RawEvent).where(RawEvent.is_invalid.is_(True))
            )
        ).scalar_one()
        assert invalid == result.events_stored

    async def test_reuploading_does_not_resurrect_the_data(
        self, ingest_db: AsyncSession
    ) -> None:
        """The dedup hashes still occupy the index, so a re-upload stores nothing."""
        journal = corpus(PRESENCE_JOURNAL)
        await make_squadron(ingest_db, monitors=journal.systems)
        admin = await make_user(ingest_db, "admin@example.test", is_global_admin=True)
        await ingest(ingest_db, journal)

        journal_file = (await ingest_db.execute(select(JournalFile))).scalar_one()
        await invalidate_journal_file(
            ingest_db, journal_file=journal_file, actor_user_id=admin.id, reason="bad data"
        )
        await ingest_db.commit()

        again = await ingest(ingest_db, journal)

        assert again.events_stored == 0
        assert again.presences_written == 0
        assert (
            await ingest_db.execute(select(func.count()).select_from(PresenceObservation))
        ).scalar_one() == 0

    async def test_an_invalidation_must_state_a_reason(
        self, ingest_db: AsyncSession
    ) -> None:
        journal = synthetic("Journal.english.log")
        await make_squadron(ingest_db, monitors={SYNTHETIC_SYSTEM})
        admin = await make_user(ingest_db, "admin@example.test", is_global_admin=True)
        await ingest(ingest_db, journal)
        journal_file = (await ingest_db.execute(select(JournalFile))).scalar_one()

        with pytest.raises(ValueError, match="record why"):
            await invalidate_journal_file(
                ingest_db, journal_file=journal_file, actor_user_id=admin.id, reason="   "
            )

    async def test_quarantine_suspends_without_destroying(
        self, ingest_db: AsyncSession
    ) -> None:
        """FR-ATR-10: "stops the bleeding without destroying evidence"."""
        journal = synthetic("Journal.english.log")
        await make_squadron(ingest_db, monitors={SYNTHETIC_SYSTEM})
        admin = await make_user(ingest_db, "admin@example.test", is_global_admin=True)
        result = await ingest(ingest_db, journal)
        cmdr = (await ingest_db.execute(select(Cmdr))).scalar_one()

        await quarantine_cmdr(
            ingest_db, cmdr_id=cmdr.id, actor_user_id=admin.id, reason="suspected edit"
        )
        await ingest_db.commit()
        await ingest_db.refresh(cmdr)

        assert cmdr.quarantined_at is not None
        assert cmdr.quarantine_reason == "suspected edit"
        # Nothing was deleted.
        assert (
            await ingest_db.execute(select(func.count()).select_from(RawEvent))
        ).scalar_one() == result.events_stored

        await release_cmdr(ingest_db, cmdr_id=cmdr.id)
        await ingest_db.commit()
        await ingest_db.refresh(cmdr)
        assert cmdr.quarantined_at is None


    async def test_invalidating_also_removes_the_activity_rows(
        self, ingest_db: AsyncSession
    ) -> None:
        """`FR-ING-16`: *derived* rows, not just presences.

        This was broken from Phase 5 until Phase 9. `activity` did not exist
        when invalidation was written, and when it arrived nobody came back:
        the FK is `ON DELETE CASCADE` but invalidation deliberately keeps the
        `journal_file` row, so the cascade never fired and a file's bounties,
        bonds and mission rows survived its invalidation - staying in
        attribution while the presences they were recorded alongside were
        deleted.
        """
        journal = corpus(ACTIVITY_JOURNAL)
        await make_squadron(ingest_db, monitors=journal.systems)
        admin = await make_user(ingest_db, "admin@example.test", is_global_admin=True)
        result = await ingest(ingest_db, journal)
        assert result.activities_written > 0, (
            "this fixture must produce activity rows or the test proves nothing"
        )

        journal_file = (await ingest_db.execute(select(JournalFile))).scalar_one()
        outcome = await invalidate_journal_file(
            ingest_db,
            journal_file=journal_file,
            actor_user_id=admin.id,
            reason="bad data",
        )
        await ingest_db.commit()

        assert outcome.activities_deleted == result.activities_written
        assert (
            await ingest_db.execute(select(func.count()).select_from(Activity))
        ).scalar_one() == 0

    async def test_invalidating_a_file_with_no_activity_rerolls_nothing(
        self, ingest_db: AsyncSession
    ) -> None:
        """The counter is honest: no resolved tick, nothing to re-roll."""
        journal = corpus(PRESENCE_JOURNAL)
        await make_squadron(ingest_db, monitors=journal.systems)
        admin = await make_user(ingest_db, "admin@example.test", is_global_admin=True)
        await ingest(ingest_db, journal)

        journal_file = (await ingest_db.execute(select(JournalFile))).scalar_one()
        outcome = await invalidate_journal_file(
            ingest_db,
            journal_file=journal_file,
            actor_user_id=admin.id,
            reason="no ticks resolved for this fixture",
        )
        await ingest_db.commit()

        assert outcome.ticks_rerolled == 0

class TestUploadSurface:
    async def test_upload_requires_an_acknowledged_privacy_notice(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """NFR-PRIV-04: an unacknowledged account cannot upload."""
        user = await make_user(
            ingest_db, "pilot@example.test", acknowledged_privacy_notice=False
        )
        await sign_in(client, user.email)

        response = await client.get("/upload")
        assert response.status_code == 403
        assert "privacy notice" in response.text

    async def test_an_acknowledged_account_sees_the_form(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        user = await make_user(ingest_db, "pilot@example.test")
        await sign_in(client, user.email)

        response = await client.get("/upload")
        assert response.status_code == 200
        assert 'name="files"' in response.text
        assert 'name="bind_unknown"' in response.text

    async def test_uploading_a_foreign_commander_is_refused_and_audited(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """FR-AUTH-06, `UC-01` 3a: a claimed FID is refused, and the attempt logged."""
        owner = await make_user(ingest_db, "owner@example.test")
        intruder = await make_user(ingest_db, "intruder@example.test")
        journal = synthetic("Journal.english.log")

        cmdr = Cmdr(fid=journal.fid or "F9000001")
        ingest_db.add(cmdr)
        await ingest_db.flush()
        ingest_db.add(UserCmdr(cmdr_id=cmdr.id, user_id=owner.id))
        await ingest_db.commit()

        await sign_in(client, intruder.email)
        page = await client.get("/upload")
        response = await client.post(
            "/upload",
            data={"csrf_token": csrf_from(page.text), "bind_unknown": "yes"},
            files={"files": (journal.name, journal.data, "text/plain")},
        )
        assert response.status_code == 303
        assert response.headers["location"] == "/upload"

        refusals = (
            await ingest_db.execute(
                select(AuditLog).where(AuditLog.action == "cmdr.bind_refused")
            )
        ).scalars().all()
        assert len(refusals) == 1
        assert refusals[0].actor_user_id == intruder.id

        # Nothing was ingested.
        assert (
            await ingest_db.execute(select(func.count()).select_from(RawEvent))
        ).scalar_one() == 0


class TestMonitoringList:
    async def test_an_officer_adds_and_removes_a_system(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        squadron = await make_squadron(ingest_db)
        officer = await make_user(ingest_db, "officer@example.test")
        ingest_db.add(
            Membership(user_id=officer.id, squadron_id=squadron.id, role="officer")
        )
        await ingest_db.commit()

        await sign_in(client, officer.email)
        added = await post_form(
            client,
            f"/squadrons/{squadron.slug}/systems",
            f"/squadrons/{squadron.slug}/systems",
            system_address=str(SYNTHETIC_SYSTEM),
            note="home",
        )
        assert added.status_code == 303

        monitored = await ingest_db.get(MonitoredSystem, (squadron.id, SYNTHETIC_SYSTEM))
        assert monitored is not None
        await ingest_db.refresh(monitored)
        assert monitored.removed_at is None
        assert monitored.note == "home"

        removed = await post_form(
            client,
            f"/squadrons/{squadron.slug}/systems/{SYNTHETIC_SYSTEM}/remove",
            f"/squadrons/{squadron.slug}/systems",
        )
        assert removed.status_code == 303

        await ingest_db.refresh(monitored)
        # FR-MON-03: ingestion stops, the row and its history stay.
        assert monitored.removed_at is not None

    async def test_a_pilot_cannot_change_the_monitoring_list(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        squadron = await make_squadron(ingest_db)
        pilot = await make_user(ingest_db, "pilot@example.test")
        ingest_db.add(Membership(user_id=pilot.id, squadron_id=squadron.id, role="pilot"))
        await ingest_db.commit()

        await sign_in(client, pilot.email)
        page = await client.get(f"/squadrons/{squadron.slug}/systems")
        assert page.status_code == 200
        assert "Add a system" not in page.text

        response = await client.post(
            f"/squadrons/{squadron.slug}/systems",
            data={"csrf_token": csrf_from(page.text), "system_address": str(SYNTHETIC_SYSTEM)},
        )
        assert response.status_code == 404
        assert (
            await ingest_db.execute(select(func.count()).select_from(MonitoredSystem))
        ).scalar_one() == 0
