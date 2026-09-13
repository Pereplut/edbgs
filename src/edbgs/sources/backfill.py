"""Writing EDSM data into the observation tables.

Implements FR-MON-02 ("Adding a system triggers an EDSM backfill of faction
influence/state history") and the storage half of FR-ING-07.

`UC-04` step 5 says why this exists: "Backfill writes historical
influence/state observations; the system page becomes useful immediately
rather than after the next tick." Without it, an officer adds a system and
stares at an empty page until somebody flies there.

**What EDSM can actually give.** `api-system-v1/factions` returns the
*current* presence of each faction, each with its own `lastUpdate`. It is
not a history feed. So "backfill" here means seeding the present state from
a third-party source, stamped with EDSM's timestamp rather than ours, not
reconstructing a series. Recorded in 06-PLAN.md rather than left as an
implied promise the code does not keep — `AS-10` already says own past
journals are never replayed, so EDSM is the only source of anything
pre-dating the squadron's own observations.

Precedence (`D-02`, 03-ARCHITECTURE.md "Source precedence"): rows land with
`source = edsm` and `source_rank = 3`. Nothing here overwrites a journal or
EDDN observation — they are separate rows, and the resolver picks between
them per tick from Phase 5. `ON CONFLICT DO NOTHING` makes a repeat backfill
of an unchanged system a no-op.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.ingest.derive import PARSER_VERSION, FactionCache
from edbgs.models.enums import SOURCE_RANK, ObservationSource
from edbgs.models.galaxy import PresenceObservation, StarSystem
from edbgs.sources.edsm import EdsmClient, EdsmFailure, SystemCandidate, SystemFactions

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class BackfillResult:
    """What one backfill wrote, for the audit entry and the officer's message."""

    system_address: int
    system_name: str
    factions_seen: int
    observations_written: int
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


async def upsert_system_header(
    session: AsyncSession, candidate: SystemCandidate, *, observed_at: datetime
) -> None:
    """Write what EDSM knows about the system itself.

    Guarded on `updated_at` like the journal path: a journal sighting is
    first-party and more recent in practice, and EDSM must not overwrite it
    with staler numbers just because the backfill ran later.
    """
    values = {
        "system_address": candidate.system_address,
        "name": candidate.name,
        "x": candidate.x,
        "y": candidate.y,
        "z": candidate.z,
        "population": candidate.population,
        "allegiance": candidate.allegiance,
        "government": candidate.government,
        "security": candidate.security,
        "economy_primary": candidate.economy,
        "updated_at": observed_at,
        "updated_source": ObservationSource.edsm,
    }
    statement = pg_insert(StarSystem).values(**values)
    statement = statement.on_conflict_do_update(
        index_elements=["system_address"],
        set_={key: statement.excluded[key] for key in values if key != "system_address"},
        where=StarSystem.updated_at < observed_at,
    )
    await session.execute(statement)


async def store_edsm_presences(
    session: AsyncSession, factions: SystemFactions
) -> int:
    """Write one presence observation per faction. Returns the number that were new."""
    if not factions.factions:
        return 0

    cache = FactionCache()
    payload: list[dict[str, object]] = []
    for presence in factions.factions:
        faction_id = await cache.id_for(session, presence.name)
        if faction_id is None:
            continue
        payload.append(
            {
                "system_address": factions.system_address,
                "faction_id": faction_id,
                "influence": presence.influence,
                "state": presence.state,
                "active_states": presence.active_states,
                "pending_states": presence.pending_states,
                "recovering_states": presence.recovering_states,
                "happiness": presence.happiness,
                "is_controlling": presence.is_controlling,
                # EDSM's own timestamp, not the time of the request: stamping
                # stale data as fresh would let it beat a real observation.
                "observed_at": presence.last_update,
                "source": ObservationSource.edsm,
                "source_rank": SOURCE_RANK[ObservationSource.edsm],
                "game_version": None,
                "cmdr_id": None,
                "journal_file_id": None,
                "parser_version": PARSER_VERSION,
            }
        )

    if not payload:
        return 0

    statement = (
        pg_insert(PresenceObservation)
        .values(payload)
        .on_conflict_do_nothing(
            index_elements=[
                PresenceObservation.system_address,
                PresenceObservation.faction_id,
                PresenceObservation.observed_at,
                PresenceObservation.source,
                text("coalesce(cmdr_id, 0)"),
            ]
        )
        .returning(PresenceObservation.id)
    )
    return len((await session.execute(statement)).scalars().all())


async def backfill_system(
    session: AsyncSession,
    client: EdsmClient,
    *,
    system_address: int,
    system_name: str | None = None,
) -> BackfillResult:
    """Fetch a system's factions from EDSM and store them.

    EDSM's factions endpoint is keyed by name, so a name is needed; when the
    caller has only an address, the one already recorded in `star_system` is
    used. A response whose `id64` disagrees with the address we asked about
    is refused rather than written under the wrong system — names are not
    unique (`D-03`), so that mismatch is a real possibility, not paranoia.
    """
    name = system_name
    if not name:
        name = (
            await session.execute(
                select(StarSystem.name).where(StarSystem.system_address == system_address)
            )
        ).scalar_one_or_none()
    if not name:
        return BackfillResult(
            system_address=system_address,
            system_name="",
            factions_seen=0,
            observations_written=0,
            error=(
                "No name is known for this system yet, and EDSM's faction "
                "endpoint is keyed by name. It will backfill once a journal "
                "names it."
            ),
        )

    factions = await client.system_factions(name)
    if isinstance(factions, EdsmFailure):
        return BackfillResult(
            system_address=system_address,
            system_name=name,
            factions_seen=0,
            observations_written=0,
            error=factions.reason,
        )

    if factions.system_address != system_address:
        return BackfillResult(
            system_address=system_address,
            system_name=name,
            factions_seen=0,
            observations_written=0,
            error=(
                f"EDSM resolved {name!r} to system {factions.system_address}, not "
                f"{system_address}. Nothing was stored — system names are not unique."
            ),
        )

    # `presence_observation.system_address` references `star_system`, and a
    # backfill can be the first thing that ever mentions a system — an
    # officer adds it by name before anybody has flown there. Write the
    # header first, from the response we already hold.
    await upsert_system_header(
        session,
        SystemCandidate(system_address=factions.system_address, name=factions.name),
        observed_at=min(
            (presence.last_update for presence in factions.factions),
            default=datetime.now(UTC),
        ),
    )
    written = await store_edsm_presences(session, factions)
    logger.info(
        "edsm.backfilled",
        extra={
            "system_address": system_address,
            "factions": len(factions.factions),
            "written": written,
        },
    )
    return BackfillResult(
        system_address=system_address,
        system_name=factions.name,
        factions_seen=len(factions.factions),
        observations_written=written,
    )


async def resolve_and_record(
    session: AsyncSession, client: EdsmClient, name: str
) -> list[SystemCandidate] | EdsmFailure:
    """Resolve a name to candidates and write the header of each (`FR-MON-01`).

    Recording the headers here means the confirmation step can show a real
    system name and population, and that a subsequent add by address has
    something to display even before any journal mentions the system.
    """
    candidates = await client.search_systems(name)
    if isinstance(candidates, EdsmFailure):
        return candidates

    now = datetime.now(UTC)
    for candidate in candidates:
        await upsert_system_header(session, candidate, observed_at=now)
    return candidates
