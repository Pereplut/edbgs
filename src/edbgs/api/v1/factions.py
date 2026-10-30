"""Faction read endpoints.

Implements two rows of 05-API.md's read table: `GET /factions?search=`
("name search within monitored data") and `GET /factions/{faction_id}`
("presence across monitored systems", `FR-UI-03`'s data).

**"Within monitored data" is the whole constraint.** The search does not
reach the galaxy; it reaches the factions this squadron has observed. A
faction nobody in the squadron has seen is `404` here even though it exists
in the game, because returning it would describe data the squadron does not
have and could not have (`FR-TEN-02`).

The rank column is computed per system rather than stored, exactly as the
faction page computes it: a faction's rank is its position among the
*other* factions in that system, which cannot be read off its own row.
"""

from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, Query
from sqlalchemy import select

from edbgs.api.v1.dependencies import (
    DbSession,
    ReadIdentity,
    ScopedSquadron,
    visible_systems,
)
from edbgs.api.v1.pagination import (
    MAX_LIMIT,
    clamp_limit,
    cursor_int,
    decode_cursor,
    encode_cursor,
)
from edbgs.auth.errors import not_found
from edbgs.bgs import presence as bgs
from edbgs.models.galaxy import Faction, PresenceObservation
from edbgs.schemas.api import Item, Meta, Page
from edbgs.schemas.api_bgs import (
    FactionDetailOut,
    FactionPresenceOut,
    FactionSummaryOut,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["factions"])


@router.get(
    "/factions",
    response_model=Page[FactionSummaryOut],
    summary="Search factions present in monitored data",
)
async def search_factions(
    identity: ReadIdentity,
    entry: ScopedSquadron,
    db: DbSession,
    search: Annotated[
        str | None,
        Query(description="Substring of the faction's name. Omit to list all."),
    ] = None,
    limit: Annotated[int | None, Query(ge=1, le=MAX_LIMIT)] = None,
    cursor: Annotated[str | None, Query()] = None,
) -> Page[FactionSummaryOut]:
    """Factions observed in the squadron's monitored systems.

    Paged on `faction.id`, which is the game's own id and is therefore
    stable across requests — unlike a name, which is display only (domain
    rule 1) and is matched here rather than keyed on.
    """
    page_size = clamp_limit(limit)
    after_id = cursor_int(decode_cursor(cursor), "faction_id")
    visible = await visible_systems(db, identity, entry)

    if not visible:
        return Page(data=[], meta=Meta(squadron=entry.squadron.slug))

    # The faction must be present in a system this squadron may see. A
    # subquery rather than a join so one faction cannot appear twice because
    # it is present in two monitored systems.
    present = (
        select(PresenceObservation.faction_id)
        .where(PresenceObservation.system_address.in_(visible))
        .distinct()
    )
    statement = (
        select(Faction)
        .where(Faction.id.in_(present))
        .order_by(Faction.id)
        .limit(page_size)
    )
    if search:
        statement = statement.where(Faction.name.ilike(f"%{search.strip()}%"))
    if after_id is not None:
        statement = statement.where(Faction.id > after_id)

    rows = list((await db.execute(statement)).scalars().all())
    data = [FactionSummaryOut.from_row(row) for row in rows]
    return Page(
        data=data,
        next_cursor=(
            encode_cursor({"faction_id": data[-1].faction_id})
            if data and len(data) == page_size
            else None
        ),
        meta=Meta(squadron=entry.squadron.slug),
    )


@router.get(
    "/factions/{faction_id}",
    response_model=Item[FactionDetailOut],
    summary="One faction across the squadron's monitored systems",
)
async def read_faction(
    faction_id: int,
    identity: ReadIdentity,
    entry: ScopedSquadron,
    db: DbSession,
) -> Item[FactionDetailOut]:
    faction = await bgs.load_faction(db, faction_id)
    if faction is None:
        raise not_found("No such faction.")

    visible = await visible_systems(db, identity, entry)
    presences = await bgs.presences_of_faction(db, faction_id, monitored_only=visible)
    if not presences and not identity.principal.is_global_admin:
        # The faction row exists, but not in any system this squadron can
        # see. Saying so would confirm that another squadron observed it.
        raise not_found("No such faction.")

    systems: list[FactionPresenceOut] = []
    for item in presences:
        in_system = await bgs.presences_in_system(db, item.system_address)
        rank = next(
            (
                index + 1
                for index, other in enumerate(in_system)
                if other.faction_id == faction_id
            ),
            None,
        )
        systems.append(
            FactionPresenceOut(
                system_address=item.system_address,
                system_name=item.system_name,
                influence=item.influence,
                rank=rank,
                state=item.state,
                is_controlling=item.is_controlling,
                observed_at=item.observed_at,
                source=item.source,
                age_seconds=item.age_seconds,
            )
        )

    return Item(
        data=FactionDetailOut(
            faction_id=faction.id,
            name=faction.name,
            government=faction.government,
            allegiance=faction.allegiance,
            is_player_faction=faction.is_player_faction,
            systems=systems,
        ),
        meta=Meta(squadron=entry.squadron.slug),
    )


__all__ = ["router"]
