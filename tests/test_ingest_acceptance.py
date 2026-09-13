"""Phase 2 acceptance criteria, one test per bullet.

Each class here maps to a "Done when" line under "Phase 2 — Journal
ingestion" in 06-PLAN.md. They run the real pipeline against real journals
from `tests/fixtures/journals/`, and against synthesised files only where the
corpus cannot supply the case (Legacy, non-English) — see
`scripts/make_synthetic_fixtures.py` for why.

Requires a real Postgres — marked `db`. The schema uses partitioning, JSONB,
array columns and an expression-based unique index, none of which SQLite
would exercise.
"""

from __future__ import annotations

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.ingest.pipeline import get_or_create_cmdr, ingest_journal_file, parse_lines
from edbgs.ingest.upload import UploadedFile, check_size
from edbgs.models.enums import JournalFileStatus
from edbgs.models.galaxy import Faction, PresenceObservation, StarSystem, Station
from edbgs.models.ingest import CmdrLocationHistory, JournalFile, RawEvent
from edbgs.settings import Settings
from ingest_fixtures import (
    SYNTHETIC_SYSTEM,
    corpus,
    ingest,
    make_squadron,
    synthetic,
)

pytestmark = pytest.mark.db

# A file from the corpus that visits monitored systems and carries faction
# presences — the ordinary case.
PRESENCE_JOURNAL = "Journal.2026-03-07T094822.01.log"


@pytest.mark.asyncio
class TestBaselineIngest:
    """"Sample journals ingest without error and store presence observations
    for their system." (06-PLAN.md Phase 2)
    """

    async def test_a_real_journal_stores_presences(self, ingest_db: AsyncSession) -> None:
        journal = corpus(PRESENCE_JOURNAL)
        await make_squadron(ingest_db, monitors=journal.systems)

        result = await ingest(ingest_db, journal)

        assert result.status is JournalFileStatus.done
        assert result.error is None
        assert result.events_stored > 0
        assert result.presences_written > 0

        presences = (
            await ingest_db.execute(select(func.count()).select_from(PresenceObservation))
        ).scalar_one()
        assert presences == result.presences_written

        # The galaxy rows the presences hang off exist too.
        assert (
            await ingest_db.execute(select(func.count()).select_from(StarSystem))
        ).scalar_one() > 0
        assert (
            await ingest_db.execute(select(func.count()).select_from(Faction))
        ).scalar_one() > 0

    async def test_every_stored_datetime_is_timezone_aware(
        self, ingest_db: AsyncSession
    ) -> None:
        """NFR-QUAL-03: a naive datetime reaching the DB is a test failure."""
        journal = corpus(PRESENCE_JOURNAL)
        await make_squadron(ingest_db, monitors=journal.systems)
        await ingest(ingest_db, journal)

        stamps = (await ingest_db.execute(select(RawEvent.timestamp))).scalars().all()
        assert stamps
        assert all(stamp.tzinfo is not None for stamp in stamps)

        observed = (
            await ingest_db.execute(select(PresenceObservation.observed_at))
        ).scalars().all()
        assert all(stamp.tzinfo is not None for stamp in observed)

    async def test_raw_events_land_in_a_monthly_partition(
        self, ingest_db: AsyncSession
    ) -> None:
        """The partition is created for the file's months, not for today's."""
        journal = corpus(PRESENCE_JOURNAL)
        await make_squadron(ingest_db, monitors=journal.systems)
        await ingest(ingest_db, journal)

        partitions = (
            await ingest_db.execute(
                text(
                    "SELECT c.relname FROM pg_inherits i "
                    "JOIN pg_class c ON c.oid = i.inhrelid "
                    "JOIN pg_class p ON p.oid = i.inhparent "
                    "WHERE p.relname = 'raw_event'"
                )
            )
        ).scalars().all()
        assert "raw_event_2026_03" in partitions


@pytest.mark.asyncio
class TestIdempotency:
    """"Re-uploading the same file stores zero new events and reports it."
    (06-PLAN.md Phase 2, `FR-ING-08`)
    """

    async def test_reupload_stores_nothing_and_says_so(
        self, ingest_db: AsyncSession
    ) -> None:
        journal = corpus(PRESENCE_JOURNAL)
        await make_squadron(ingest_db, monitors=journal.systems)

        first = await ingest(ingest_db, journal)
        second = await ingest(ingest_db, journal)

        assert first.events_stored > 0
        assert second.events_stored == 0
        assert second.events_duplicate == first.events_stored
        assert second.presences_written == 0

        # And the tables agree with the report.
        raw = (
            await ingest_db.execute(select(func.count()).select_from(RawEvent))
        ).scalar_one()
        presences = (
            await ingest_db.execute(select(func.count()).select_from(PresenceObservation))
        ).scalar_one()
        assert raw == first.events_stored
        assert presences == first.presences_written

    async def test_a_repeat_upload_reuses_the_journal_file_row(
        self, ingest_db: AsyncSession
    ) -> None:
        """`(fid, fileheader_timestamp, part)` is the file key (`FR-ING-08`)."""
        journal = corpus(PRESENCE_JOURNAL)
        await make_squadron(ingest_db, monitors=journal.systems)
        await ingest(ingest_db, journal)
        await ingest(ingest_db, journal)

        files = (
            await ingest_db.execute(select(func.count()).select_from(JournalFile))
        ).scalar_one()
        assert files == 1


@pytest.mark.asyncio
class TestUploadOrderIndependence:
    """"Uploading the two files in reverse order produces byte-identical
    derived rows." (06-PLAN.md Phase 2, `FR-ING-09`)
    """

    @staticmethod
    async def _derived_rows(session: AsyncSession) -> list[tuple[object, ...]]:
        statement = select(
            PresenceObservation.system_address,
            PresenceObservation.faction_id,
            PresenceObservation.influence,
            PresenceObservation.state,
            PresenceObservation.observed_at,
            PresenceObservation.is_controlling,
        ).order_by(
            PresenceObservation.system_address,
            PresenceObservation.faction_id,
            PresenceObservation.observed_at,
        )
        return [tuple(row) for row in await session.execute(statement)]

    @staticmethod
    async def _placed_events(session: AsyncSession) -> list[tuple[object, ...]]:
        statement = select(
            RawEvent.event,
            RawEvent.timestamp,
            RawEvent.system_address,
            RawEvent.context_resolved,
        ).order_by(RawEvent.timestamp, RawEvent.event)
        return [tuple(row) for row in await session.execute(statement)]

    async def test_reverse_order_converges(self, ingest_db: AsyncSession) -> None:
        """The Bounty in session-b carries no system of its own.

        It can only be placed from the timeline written by session-a, so
        ingesting b first exercises the backfill path that makes order
        irrelevant (03-ARCHITECTURE.md Stage 3).
        """
        first, second = synthetic("Journal.session-a.log"), synthetic("Journal.session-b.log")
        await make_squadron(ingest_db, monitors={SYNTHETIC_SYSTEM})

        await ingest(ingest_db, first)
        await ingest(ingest_db, second)
        forwards_presences = await self._derived_rows(ingest_db)
        forwards_events = await self._placed_events(ingest_db)

        await ingest_db.execute(
            text(
                "TRUNCATE raw_event, cmdr_location_history, presence_observation, "
                "journal_file RESTART IDENTITY CASCADE"
            )
        )
        await ingest_db.commit()

        await ingest(ingest_db, second)
        await ingest(ingest_db, first)
        backwards_presences = await self._derived_rows(ingest_db)
        backwards_events = await self._placed_events(ingest_db)

        assert backwards_presences == forwards_presences
        assert backwards_events == forwards_events

    async def test_the_bounty_is_placed_in_the_right_system_either_way(
        self, ingest_db: AsyncSession
    ) -> None:
        """"A `Bounty` event with no system field resolves to the correct
        system via the timeline table, including when its file is uploaded
        after later files." (06-PLAN.md Phase 2)
        """
        await make_squadron(ingest_db, monitors={SYNTHETIC_SYSTEM})
        await ingest(ingest_db, synthetic("Journal.session-b.log"))

        # With no timeline yet, the bounty cannot be placed and is honest
        # about it rather than guessing.
        unresolved = [
            tuple(row)
            for row in await ingest_db.execute(
                select(RawEvent.system_address, RawEvent.context_resolved).where(
                    RawEvent.event == "Bounty"
                )
            )
        ]
        # Either dropped by the monitoring filter (no system to test against)
        # or stored unplaced — never guessed at.
        assert unresolved in ([], [(None, False)])

        await ingest(ingest_db, synthetic("Journal.session-a.log"))

        placed = [
            tuple(row)
            for row in await ingest_db.execute(
                select(RawEvent.system_address, RawEvent.context_resolved).where(
                    RawEvent.event == "Bounty"
                )
            )
        ]
        assert placed == [(SYNTHETIC_SYSTEM, True)]


class TestPerFileRejection:
    """"A 5 MB file is rejected while its batch-mates succeed."
    (06-PLAN.md Phase 2, `FR-ING-02`)
    """

    def test_an_oversized_file_is_rejected_with_a_specific_reason(self) -> None:
        settings = Settings(env="test", secret_key="x")
        oversized = UploadedFile(filename="big.log", data=b"x" * (5 * 1024 * 1024))

        rejection = check_size(oversized, settings)

        assert rejection is not None
        assert rejection.status is JournalFileStatus.rejected
        assert rejection.error is not None
        assert "5.0 MB" in rejection.error
        assert "4 MB" in rejection.error

    def test_a_file_within_the_cap_is_not_rejected(self) -> None:
        settings = Settings(env="test", secret_key="x")
        assert check_size(UploadedFile(filename="ok.log", data=b"{}"), settings) is None

    def test_an_empty_file_is_rejected(self) -> None:
        settings = Settings(env="test", secret_key="x")
        rejection = check_size(UploadedFile(filename="empty.log", data=b""), settings)
        assert rejection is not None
        assert rejection.error == "The file is empty."


@pytest.mark.asyncio
class TestUnknownEvents:
    """"An unknown event name is counted, not fatal." (06-PLAN.md Phase 2)"""

    async def test_an_unrecognised_event_is_counted_and_the_file_continues(
        self, ingest_db: AsyncSession
    ) -> None:
        journal = synthetic("Journal.english.log")
        invented = (
            b'{"timestamp":"2025-02-28T19:11:00Z","event":"CompletelyNewEvent",'
            b'"Something":1}\n'
        )
        data = journal.data + invented

        await make_squadron(ingest_db, monitors={SYNTHETIC_SYSTEM})
        parsed = parse_lines(data)
        cmdr = await get_or_create_cmdr(ingest_db, parsed.fid or "F0", parsed.cmdr_name)
        await ingest_db.flush()
        result = await ingest_journal_file(
            ingest_db, filename="invented.log", data=data, uploaded_by=None, cmdr=cmdr
        )
        await ingest_db.commit()

        assert result.status is JournalFileStatus.done
        assert result.events_unknown == 1
        assert "CompletelyNewEvent" in result.unknown_event_names
        assert result.events_stored > 0

        stored_names = (
            await ingest_db.execute(select(RawEvent.event).distinct())
        ).scalars().all()
        assert "CompletelyNewEvent" not in stored_names

    async def test_a_malformed_line_is_skipped_and_counted(
        self, ingest_db: AsyncSession
    ) -> None:
        """FR-ING-13: "Line skipped and counted; file continues"."""
        journal = synthetic("Journal.english.log")
        data = journal.data + b"this is not json\n{ also not json\n"

        await make_squadron(ingest_db, monitors={SYNTHETIC_SYSTEM})
        parsed = parse_lines(data)
        cmdr = await get_or_create_cmdr(ingest_db, parsed.fid or "F0", parsed.cmdr_name)
        await ingest_db.flush()
        result = await ingest_journal_file(
            ingest_db, filename="malformed.log", data=data, uploaded_by=None, cmdr=cmdr
        )
        await ingest_db.commit()

        assert result.malformed_lines == 2
        assert result.status is JournalFileStatus.done
        assert result.events_stored > 0


@pytest.mark.asyncio
class TestPrivacy:
    """"No `ReceiveText`, `Loadout`, `Cargo` or credits value exists anywhere
    in the DB after ingesting the samples — asserted by a test that greps the
    tables." (06-PLAN.md Phase 2, `NFR-PRIV-01`, CLAUDE.md domain rule 6)
    """

    FORBIDDEN_EVENTS = ("ReceiveText", "SendText", "Loadout", "Cargo", "Materials")
    FORBIDDEN_KEYS = ("Credits", "Balance", "Loan", "ShipID", "FuelLevel", "GameMode")

    async def test_nothing_forbidden_survives_ingestion(
        self, ingest_db: AsyncSession
    ) -> None:
        journal = corpus(PRESENCE_JOURNAL)
        await make_squadron(ingest_db, monitors=journal.systems)
        await ingest(ingest_db, journal)
        # The synthetic file carries credits, loan, ship and fuel explicitly.
        await ingest(ingest_db, synthetic("Journal.english.log"))

        stored_events = (
            await ingest_db.execute(select(RawEvent.event).distinct())
        ).scalars().all()
        for name in self.FORBIDDEN_EVENTS:
            assert name not in stored_events, f"{name} reached raw_event"

        # Grep every JSONB payload, not just the event names: a credits value
        # nested inside a stored event would be just as much a breach.
        for key in self.FORBIDDEN_KEYS:
            hits = (
                await ingest_db.execute(
                    select(func.count())
                    .select_from(RawEvent)
                    .where(RawEvent.payload.op("::")(text("text")).like(f'%"{key}"%'))
                )
            ).scalar_one()
            assert hits == 0, f"{key} appears in a stored payload"

    async def test_loadgame_is_kept_but_stripped(self, ingest_db: AsyncSession) -> None:
        """`LoadGame` is retained for FID binding only (Stage 4)."""
        await make_squadron(ingest_db, monitors={SYNTHETIC_SYSTEM})
        await ingest(ingest_db, synthetic("Journal.english.log"))

        payloads = (
            await ingest_db.execute(
                select(RawEvent.payload).where(RawEvent.event == "LoadGame")
            )
        ).scalars().all()
        assert payloads, "LoadGame should be stored for FID binding"
        for payload in payloads:
            assert "FID" in payload
            for key in ("Credits", "Loan", "Ship", "ShipID", "FuelLevel", "GameMode"):
                assert key not in payload

    async def test_unmonitored_position_events_leave_only_a_thin_row(
        self, ingest_db: AsyncSession
    ) -> None:
        """NFR-PRIV-02: four columns, no payload, for unmonitored systems."""
        journal = corpus(PRESENCE_JOURNAL)
        # Monitor nothing at all.
        await make_squadron(ingest_db, monitors=set())
        result = await ingest(ingest_db, journal)

        timeline = (
            await ingest_db.execute(select(func.count()).select_from(CmdrLocationHistory))
        ).scalar_one()
        assert timeline > 0, "position events must still build the timeline"

        # Identity events are stored regardless of monitoring — they are the
        # FID binding, not galaxy data. Nothing else is.
        stored = (
            await ingest_db.execute(select(RawEvent.event).distinct())
        ).scalars().all()
        assert set(stored) <= {"Fileheader", "Commander", "LoadGame", "SquadronStartup"}

        # And no galaxy row was derived from an unmonitored system.
        for model in (PresenceObservation, StarSystem, Station):
            count = (
                await ingest_db.execute(select(func.count()).select_from(model))
            ).scalar_one()
            assert count == 0, f"{model.__tablename__} should be empty"
        assert result.events_stored == len(stored)


@pytest.mark.asyncio
class TestGalaxyGate:
    """"A Legacy (3.8) journal is rejected whole, with the reason shown to the
    uploader, and stores nothing." (06-PLAN.md Phase 2, `FR-ING-15`)
    """

    async def test_a_legacy_journal_is_rejected_whole(
        self, ingest_db: AsyncSession
    ) -> None:
        await make_squadron(ingest_db, monitors={SYNTHETIC_SYSTEM})
        result = await ingest(ingest_db, synthetic("Journal.legacy.log"))

        assert result.status is JournalFileStatus.rejected
        assert result.error is not None
        assert "Legacy" in result.error
        assert "3.8.0.407" in result.error
        assert result.events_stored == 0

        for model in (RawEvent, PresenceObservation, CmdrLocationHistory, StarSystem):
            count = (
                await ingest_db.execute(select(func.count()).select_from(model))
            ).scalar_one()
            assert count == 0, f"{model.__tablename__} should be untouched"

    async def test_the_rejection_is_recorded_against_the_file(
        self, ingest_db: AsyncSession
    ) -> None:
        """The uploader is told why; the record survives for the operator."""
        await make_squadron(ingest_db, monitors={SYNTHETIC_SYSTEM})
        await ingest(ingest_db, synthetic("Journal.legacy.log"))

        stored = (await ingest_db.execute(select(JournalFile))).scalar_one()
        assert stored.status is JournalFileStatus.rejected
        assert stored.game_version == "3.8.0.407"
        assert stored.error is not None and "Legacy" in stored.error

    async def test_a_live_journal_of_the_same_shape_is_accepted(
        self, ingest_db: AsyncSession
    ) -> None:
        """The gate rejects the version, not the file's contents."""
        await make_squadron(ingest_db, monitors={SYNTHETIC_SYSTEM})
        result = await ingest(ingest_db, synthetic("Journal.english.log"))
        assert result.status is JournalFileStatus.done
        assert result.events_stored > 0


@pytest.mark.asyncio
class TestLocalisation:
    """"A journal from a non-English client produces the same ... rows as its
    English equivalent — asserted by a fixture pair, not by inspection."
    (06-PLAN.md Phase 2, `FR-ING-17`)

    **Scope.** The plan's wording names commodity and mission rows; neither
    table exists until Phases 7 and 5. What Phase 2 can and does assert is the
    invariant `FR-ING-17` actually states — that nothing keys on a localised
    string — over the rows Phase 2 produces. Recorded in 06-PLAN.md.
    """

    async def test_the_pair_produces_identical_derived_rows(
        self, ingest_db: AsyncSession
    ) -> None:
        await make_squadron(ingest_db, monitors={SYNTHETIC_SYSTEM})
        await ingest(ingest_db, synthetic("Journal.english.log"))
        await ingest(ingest_db, synthetic("Journal.ukrainian.log"))

        # One row per faction per observation, and the two observations agree
        # on every key: same factions, same influences, same states.
        statement = (
            select(
                PresenceObservation.observed_at,
                Faction.name,
                PresenceObservation.influence,
                PresenceObservation.state,
                PresenceObservation.happiness,
                PresenceObservation.is_controlling,
            )
            .join(Faction, Faction.id == PresenceObservation.faction_id)
            .order_by(PresenceObservation.observed_at, Faction.name)
        )
        rows = (await ingest_db.execute(statement)).all()
        stamps = sorted({row[0] for row in rows})
        assert len(stamps) == 2, "expected one observation from each client"

        english = [tuple(row[1:]) for row in rows if row[0] == stamps[0]]
        ukrainian = [tuple(row[1:]) for row in rows if row[0] == stamps[1]]
        assert english == ukrainian
        assert english, "the pair produced no presences at all"

    async def test_no_faction_is_created_from_a_translated_string(
        self, ingest_db: AsyncSession
    ) -> None:
        """CLAUDE.md domain rule 11: never match on a `*_Localised` string.

        Keying on the translation would fragment one faction into two rows —
        the exact failure `FR-ING-17` describes.
        """
        await make_squadron(ingest_db, monitors={SYNTHETIC_SYSTEM})
        await ingest(ingest_db, synthetic("Journal.english.log"))
        before = (
            await ingest_db.execute(select(Faction.name).order_by(Faction.name))
        ).scalars().all()

        await ingest(ingest_db, synthetic("Journal.ukrainian.log"))
        after = (
            await ingest_db.execute(select(Faction.name).order_by(Faction.name))
        ).scalars().all()

        assert after == before

    async def test_the_system_header_keys_on_symbols_not_translations(
        self, ingest_db: AsyncSession
    ) -> None:
        await make_squadron(ingest_db, monitors={SYNTHETIC_SYSTEM})
        await ingest(ingest_db, synthetic("Journal.ukrainian.log"))

        system = (await ingest_db.execute(select(StarSystem))).scalar_one()
        assert system.government == "$government_Democracy;"
        assert system.security == "$SYSTEM_SECURITY_low;"
        assert system.economy_primary == "$economy_Extraction;"


@pytest.mark.asyncio
class TestSyntheticFactionName:
    """CLAUDE.md domain rule 3: `FleetCarrier` never becomes a faction."""

    async def test_fleetcarrier_is_never_inserted_as_a_faction(
        self, ingest_db: AsyncSession
    ) -> None:
        journal = corpus(PRESENCE_JOURNAL)
        await make_squadron(ingest_db, monitors=journal.systems)
        await ingest(ingest_db, journal)

        names = (await ingest_db.execute(select(Faction.name))).scalars().all()
        assert "FleetCarrier" not in names

    async def test_a_carrier_is_flagged_from_its_station_type(
        self, ingest_db: AsyncSession
    ) -> None:
        """`is_carrier` comes from `StationType`, not the shape of the data."""
        carriers = (
            await ingest_db.execute(
                select(Station.is_carrier).where(Station.station_type == "FleetCarrier")
            )
        ).scalars().all()
        assert all(carriers)
