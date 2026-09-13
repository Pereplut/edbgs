"""The EDSM client: resolution, failure handling and backfill.

Covers FR-MON-01/02 and the on-demand half of FR-ING-07, and CLAUDE.md's
rule that every external call has "an explicit timeout, bounded retry with
jitter, and a typed failure result. No bare `except`."

No test here opens a socket: `EdsmClient` takes a transport, and the tests
supply a canned one (`tests/edsm_fixtures.py`).
"""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.models.enums import ObservationSource
from edbgs.models.galaxy import Faction, PresenceObservation, StarSystem
from edbgs.sources.backfill import backfill_system, resolve_and_record
from edbgs.sources.edsm import EdsmClient, EdsmFailure
from edsm_fixtures import (
    AMBIGUOUS_SEARCH_RESPONSE,
    FACTIONS_RESPONSE,
    HR_415_ADDRESS,
    counting_transport,
    stub_transport,
    timeout_transport,
)

pytestmark = pytest.mark.asyncio


class TestResolution:
    async def test_a_name_resolves_to_a_candidate_with_id64(self) -> None:
        client = EdsmClient(transport=stub_transport())
        candidates = await client.search_systems("HR 415")

        assert not isinstance(candidates, EdsmFailure)
        assert len(candidates) == 1
        assert candidates[0].system_address == HR_415_ADDRESS
        assert candidates[0].name == "HR 415"
        assert candidates[0].population == 169628655
        assert candidates[0].controlling_faction == "Errantry Alliance of Narvert"

    async def test_an_ambiguous_name_returns_every_candidate(self) -> None:
        """`UC-04` 2a — the officer disambiguates, the server does not guess."""
        client = EdsmClient(transport=stub_transport(search=AMBIGUOUS_SEARCH_RESPONSE))
        candidates = await client.search_systems("Col 285 Sector AB")

        assert not isinstance(candidates, EdsmFailure)
        assert len(candidates) == 2
        assert {candidate.system_address for candidate in candidates} == {
            111111111111,
            222222222222,
        }
        # Coordinates are what makes two same-named systems distinguishable.
        assert candidates[0].coordinates != candidates[1].coordinates

    async def test_an_unknown_name_is_an_empty_list_not_a_failure(self) -> None:
        client = EdsmClient(transport=stub_transport(search=[]))
        candidates = await client.search_systems("Nowhere At All")
        assert candidates == []

    async def test_a_blank_name_never_reaches_the_network(self) -> None:
        transport, calls = counting_transport(lambda _n: httpx.Response(200, json=[]))
        client = EdsmClient(transport=transport)

        result = await client.search_systems("   ")

        assert isinstance(result, EdsmFailure)
        assert calls["count"] == 0


class TestFactions:
    async def test_factions_parse_with_edsm_timestamps(self) -> None:
        client = EdsmClient(transport=stub_transport())
        result = await client.system_factions("HR 415")

        assert not isinstance(result, EdsmFailure)
        assert result.system_address == HR_415_ADDRESS
        assert result.controlling_faction == "Errantry Alliance of Narvert"
        assert len(result.factions) == 2

        controlling = next(row for row in result.factions if row.is_controlling)
        assert controlling.name == "Errantry Alliance of Narvert"
        assert controlling.influence == pytest.approx(0.590278)

        unrest = next(row for row in result.factions if row.name.startswith("Movement"))
        assert unrest.active_states == ["CivilUnrest"]
        assert unrest.pending_states == ["Boom"]
        # EDSM's own timestamp, not now.
        assert unrest.last_update == datetime.fromtimestamp(1740769816, tz=UTC)
        assert unrest.last_update.tzinfo is not None

    async def test_a_faction_without_a_timestamp_is_dropped(self) -> None:
        """No defensible `observed_at` means no row.

        Inventing one would let stale data compete in precedence against real
        observations (`FR-BGS-08`).
        """
        payload = dict(FACTIONS_RESPONSE)
        payload["factions"] = [
            {"name": "Timeless Collective", "influence": 0.5},
            *FACTIONS_RESPONSE["factions"],
        ]
        client = EdsmClient(transport=stub_transport(factions=payload))

        result = await client.system_factions("HR 415")
        assert not isinstance(result, EdsmFailure)
        assert "Timeless Collective" not in {row.name for row in result.factions}

    async def test_a_response_without_id64_is_refused(self) -> None:
        payload = {key: value for key, value in FACTIONS_RESPONSE.items() if key != "id64"}
        client = EdsmClient(transport=stub_transport(factions=payload))

        result = await client.system_factions("HR 415")
        assert isinstance(result, EdsmFailure)
        assert "id64" in result.reason
        assert result.retryable is False


class TestFailureHandling:
    async def test_a_timeout_is_a_typed_failure_not_an_exception(self) -> None:
        client = EdsmClient(transport=timeout_transport(), max_attempts=1)
        result = await client.search_systems("HR 415")

        assert isinstance(result, EdsmFailure)
        assert "timed out" in result.reason
        assert bool(result) is False

    async def test_a_server_error_is_retried_up_to_the_bound(self) -> None:
        transport, calls = counting_transport(lambda _n: httpx.Response(503))
        client = EdsmClient(transport=transport, max_attempts=3, timeout_seconds=0.1)

        result = await client.search_systems("HR 415")

        assert isinstance(result, EdsmFailure)
        assert calls["count"] == 3, "must stop at the bound, not retry forever"

    async def test_a_transient_failure_recovers(self) -> None:
        client = EdsmClient(transport=stub_transport(fail_times=2), max_attempts=3)
        candidates = await client.search_systems("HR 415")

        assert not isinstance(candidates, EdsmFailure)
        assert len(candidates) == 1

    async def test_a_client_error_is_not_retried(self) -> None:
        """A 404 will fail identically forever; retrying only wastes the wait."""
        transport, calls = counting_transport(lambda _n: httpx.Response(404))
        client = EdsmClient(transport=transport, max_attempts=3)

        result = await client.search_systems("HR 415")

        assert isinstance(result, EdsmFailure)
        assert result.retryable is False
        assert calls["count"] == 1

    async def test_html_served_with_a_200_is_a_failure_not_a_crash(self) -> None:
        transport, _calls = counting_transport(
            lambda _n: httpx.Response(200, text="<html>down for maintenance</html>")
        )
        client = EdsmClient(transport=transport)

        result = await client.search_systems("HR 415")
        assert isinstance(result, EdsmFailure)
        assert "not JSON" in result.reason


@pytest.mark.db
class TestBackfill:
    async def test_backfill_writes_presences_at_edsm_timestamps(
        self, ingest_db: AsyncSession
    ) -> None:
        """FR-MON-02, `UC-04` step 5."""
        client = EdsmClient(transport=stub_transport())

        result = await backfill_system(
            ingest_db, client, system_address=HR_415_ADDRESS, system_name="HR 415"
        )
        await ingest_db.commit()

        assert result.ok
        assert result.factions_seen == 2
        assert result.observations_written == 2

        rows = (await ingest_db.execute(select(PresenceObservation))).scalars().all()
        assert len(rows) == 2
        for row in rows:
            assert row.source is ObservationSource.edsm
            assert row.source_rank == 3
            assert row.cmdr_id is None
            assert row.observed_at == datetime.fromtimestamp(1740769816, tz=UTC)

    async def test_backfilling_twice_writes_nothing_new(
        self, ingest_db: AsyncSession
    ) -> None:
        client = EdsmClient(transport=stub_transport())

        first = await backfill_system(
            ingest_db, client, system_address=HR_415_ADDRESS, system_name="HR 415"
        )
        await ingest_db.commit()
        second = await backfill_system(
            ingest_db, client, system_address=HR_415_ADDRESS, system_name="HR 415"
        )
        await ingest_db.commit()

        assert first.observations_written == 2
        assert second.observations_written == 0

    async def test_a_mismatched_id64_stores_nothing(
        self, ingest_db: AsyncSession
    ) -> None:
        """System names are not unique (`D-03`) — a mismatch is a real risk."""
        client = EdsmClient(transport=stub_transport())

        result = await backfill_system(
            ingest_db, client, system_address=999999999, system_name="HR 415"
        )
        await ingest_db.commit()

        assert not result.ok
        assert result.error is not None and "not 999999999" in result.error
        assert (
            await ingest_db.execute(select(func.count()).select_from(PresenceObservation))
        ).scalar_one() == 0

    async def test_an_edsm_outage_is_reported_not_raised(
        self, ingest_db: AsyncSession
    ) -> None:
        client = EdsmClient(transport=timeout_transport(), max_attempts=1)

        result = await backfill_system(
            ingest_db, client, system_address=HR_415_ADDRESS, system_name="HR 415"
        )

        assert not result.ok
        assert result.error is not None and "timed out" in result.error

    async def test_resolution_records_the_system_header(
        self, ingest_db: AsyncSession
    ) -> None:
        client = EdsmClient(transport=stub_transport())

        candidates = await resolve_and_record(ingest_db, client, "HR 415")
        await ingest_db.commit()

        assert not isinstance(candidates, EdsmFailure)
        system = await ingest_db.get(StarSystem, HR_415_ADDRESS)
        assert system is not None
        assert system.name == "HR 415"
        assert system.population == 169628655
        assert system.updated_source is ObservationSource.edsm

    async def test_fleetcarrier_is_never_created_as_a_faction(
        self, ingest_db: AsyncSession
    ) -> None:
        """CLAUDE.md domain rule 3 holds on the EDSM path too."""
        payload = dict(FACTIONS_RESPONSE)
        payload["factions"] = [
            {"name": "FleetCarrier", "influence": 0.0, "lastUpdate": 1740769816},
            *FACTIONS_RESPONSE["factions"],
        ]
        client = EdsmClient(transport=stub_transport(factions=payload))

        await backfill_system(
            ingest_db, client, system_address=HR_415_ADDRESS, system_name="HR 415"
        )
        await ingest_db.commit()

        names = (await ingest_db.execute(select(Faction.name))).scalars().all()
        assert "FleetCarrier" not in names
