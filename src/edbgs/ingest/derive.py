"""Stage 6 derivation: systems, stations and faction presences.

Implements the presence and station rows of 04-DATA-MODEL.md's event mapping
(`FR-BGS-01/03/08`). Activity, missions and market derivation are Phase 5 and
Phase 7 respectively — the raw events for them are stored now, which is what
makes deriving them later possible without re-uploading anything
(`FR-ING-14`, `D-08`).

Everything here is written with `parser_version` so a parser fix can rebuild
these rows from retained raw events rather than needing the files again.

Two rules from CLAUDE.md are enforced at this boundary because this is where
names first become rows:

- rule 3: `"FleetCarrier"` is a synthetic `StationFaction.Name` and is never
  inserted into `faction`;
- rule 11: states, governments and allegiances are keyed on their symbols;
  `*_Localised` values are display text and are never matched on.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.ingest.events import FactionPresence, PositionEvent
from edbgs.models.enums import SOURCE_RANK, ObservationSource
from edbgs.models.galaxy import Faction, PresenceObservation, StarSystem, Station

logger = logging.getLogger(__name__)

PARSER_VERSION = 1
"""Bumped whenever derivation changes meaning, so rows can be rebuilt (`FR-ING-14`)."""

SYNTHETIC_FACTION_NAMES = frozenset({"FleetCarrier"})
"""Never inserted into `faction` (04-DATA-MODEL.md; CLAUDE.md domain rule 3)."""

CARRIER_STATION_TYPES = frozenset({"FleetCarrier", "DockableFleetCarrier"})
"""`is_carrier` is decided from `StationType`, never from the shape of the data."""


@dataclass
class FactionCache:
    """Resolves faction names to ids once per job rather than once per row."""

    ids: dict[str, int] = field(default_factory=dict)

    async def id_for(self, session: AsyncSession, name: str) -> int | None:
        """Return the faction id for `name`, creating the row on first sight.

        Returns None for a synthetic marker, which is the caller's signal to
        skip rather than an error: `Location` on a fleet carrier legitimately
        reports `StationFaction: {"Name": "FleetCarrier"}`.
        """
        name = name.strip()
        if not name or name in SYNTHETIC_FACTION_NAMES:
            return None
        if name in self.ids:
            return self.ids[name]

        existing = (
            await session.execute(select(Faction.id).where(Faction.name == name))
        ).scalar_one_or_none()
        if existing is None:
            statement = (
                pg_insert(Faction)
                .values(name=name)
                .on_conflict_do_nothing(index_elements=["name"])
                .returning(Faction.id)
            )
            existing = (await session.execute(statement)).scalar_one_or_none()
            if existing is None:
                # Lost the race with a concurrent writer; read theirs.
                existing = (
                    await session.execute(select(Faction.id).where(Faction.name == name))
                ).scalar_one()

        self.ids[name] = int(existing)
        return int(existing)


async def upsert_star_system(
    session: AsyncSession,
    event: PositionEvent,
    *,
    controlling_faction_id: int | None,
    observed_at: datetime,
) -> bool:
    """Insert or refresh the system header. Returns True if a row was written.

    Header fields are refreshed on every sighting rather than written once:
    `Population` changes between sessions for the same system
    (04-DATA-MODEL.md "Notes from the sample data"), which is why
    `updated_at`/`updated_source` exist.

    A stale sighting never overwrites a fresher one — files arrive out of
    order (`FR-ING-09`), so the guard is on `updated_at`, not on arrival.
    """
    if event.system_address is None or not event.star_system:
        return False

    values = {
        "system_address": event.system_address,
        "name": event.star_system,
        "population": event.population,
        "allegiance": event.system_allegiance,
        "government": event.system_government,
        "security": event.system_security,
        "economy_primary": event.system_economy,
        "economy_secondary": event.system_second_economy,
        "controlling_faction_id": controlling_faction_id,
        "updated_at": observed_at,
        "updated_source": ObservationSource.journal,
    }
    if event.star_pos and len(event.star_pos) == 3:
        values["x"], values["y"], values["z"] = event.star_pos

    statement = pg_insert(StarSystem).values(**values)
    statement = statement.on_conflict_do_update(
        index_elements=["system_address"],
        set_={
            key: statement.excluded[key]
            for key in values
            if key not in {"system_address"}
        },
        where=StarSystem.updated_at < observed_at,
    )
    await session.execute(statement)
    return True


async def upsert_station(
    session: AsyncSession,
    event: PositionEvent,
    *,
    controlling_faction_id: int | None,
    observed_at: datetime,
) -> bool:
    """Insert or refresh a station from `Docked` / `Location`."""
    if event.market_id is None or not event.station_name:
        return False

    values = {
        "market_id": event.market_id,
        "system_address": event.system_address,
        "name": event.station_name,
        "station_type": event.station_type,
        "is_carrier": (event.station_type or "") in CARRIER_STATION_TYPES,
        "controlling_faction_id": controlling_faction_id,
        "distance_ls": event.distance_from_star_ls,
        "services": event.station_services,
        "economies": event.station_economies,
        "landing_pads": event.landing_pads,
        "updated_at": observed_at,
        "updated_source": ObservationSource.journal,
    }
    if isinstance(event.landing_pads, dict):
        values["pad_large"] = event.landing_pads.get("Large")
        values["pad_medium"] = event.landing_pads.get("Medium")
        values["pad_small"] = event.landing_pads.get("Small")

    statement = pg_insert(Station).values(**values)
    statement = statement.on_conflict_do_update(
        index_elements=["market_id"],
        set_={key: statement.excluded[key] for key in values if key != "market_id"},
        where=Station.updated_at < observed_at,
    )
    await session.execute(statement)
    return True


@dataclass(frozen=True, slots=True)
class PresenceRow:
    """One presence observation, ready to insert."""

    system_address: int
    faction_id: int
    influence: float | None
    state: str | None
    active_states: list[str]
    pending_states: list[str]
    recovering_states: list[str]
    happiness: str | None
    is_controlling: bool


def presence_rows_from(
    event: PositionEvent, faction_ids: dict[str, int]
) -> list[PresenceRow]:
    """Map `Factions[]` to presence rows. Pure, so it is cheap to test."""
    if event.system_address is None:
        return []

    controlling = event.controlling_faction_name
    rows: list[PresenceRow] = []
    for presence in event.factions:
        faction_id = faction_ids.get(presence.name)
        if faction_id is None:
            continue
        rows.append(
            PresenceRow(
                system_address=event.system_address,
                faction_id=faction_id,
                influence=presence.influence,
                state=presence.faction_state,
                active_states=FactionPresence.state_names(presence.active_states),
                pending_states=FactionPresence.state_names(presence.pending_states),
                recovering_states=FactionPresence.state_names(presence.recovering_states),
                happiness=presence.happiness,
                is_controlling=presence.name == controlling,
            )
        )
    return rows


async def write_presences(
    session: AsyncSession,
    rows: list[PresenceRow],
    *,
    observed_at: datetime,
    cmdr_id: int | None,
    journal_file_id: int | None,
    game_version: str | None,
) -> int:
    """Insert presence observations, ignoring ones already recorded.

    `ON CONFLICT DO NOTHING` against the `(system, faction, observed_at,
    source, cmdr)` uniqueness rule: re-ingesting a file must derive nothing
    new (06-PLAN.md Phase 2, "Re-uploading the same file stores zero new
    events and reports it").
    """
    if not rows:
        return 0

    payload = [
        {
            "system_address": row.system_address,
            "faction_id": row.faction_id,
            "influence": row.influence,
            "state": row.state,
            "active_states": row.active_states,
            "pending_states": row.pending_states,
            "recovering_states": row.recovering_states,
            "happiness": row.happiness,
            "is_controlling": row.is_controlling,
            "observed_at": observed_at,
            "source": ObservationSource.journal,
            "source_rank": SOURCE_RANK[ObservationSource.journal],
            "game_version": game_version,
            "cmdr_id": cmdr_id,
            "journal_file_id": journal_file_id,
            "parser_version": PARSER_VERSION,
        }
        for row in rows
    ]
    statement = (
        pg_insert(PresenceObservation)
        .values(payload)
        # Inferred by column list, not by name: the uniqueness rule uses
        # `coalesce(cmdr_id, 0)`, so it is a unique *index* rather than a
        # constraint, and `ON CONFLICT ON CONSTRAINT` cannot name one. The
        # expression here must match the index definition exactly.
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
    # RETURNING rather than rowcount: `Result.rowcount` is not part of the
    # typed async API, and the count that matters is how many rows were
    # actually new — a conflicting row returns nothing.
    return len((await session.execute(statement)).scalars().all())
