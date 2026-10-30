"""Station and commodity-search read endpoints.

Implements FR-API-01 over two rows of 05-API.md's read table:
`GET /stations/{market_id}` and
`GET /market/search?commodity&mode&min_pad&max_age_hours&include_carriers`.

Both go through `edbgs.market.queries`, where tenancy is a SQL predicate
and carriers are excluded unless asked for (`FR-MKT-03`) — the JSON surface
gets those properties by using the same queries the pages use, not by
remembering to apply them.

`/market/search` takes a **commodity id**, as the spec's parameter list
does, because a search term can match several commodities and a machine
client has no "which one did you mean?" page to show. The free-text term is
accepted too, and a term matching more than one commodity is a
`validation_failed` listing the candidates rather than a guess
(`edbgs.api.html.market` renders the same choice for a human).
"""

from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, Query

from edbgs.api.v1.dependencies import (
    DbSession,
    ReadIdentity,
    ScopedSquadron,
    visible_systems,
)
from edbgs.api.v1.pagination import MAX_LIMIT, clamp_limit
from edbgs.auth.errors import not_found, validation_failed
from edbgs.market import queries
from edbgs.market.queries import PadSize, SearchMode
from edbgs.schemas.api import Item, Meta, Page
from edbgs.schemas.api_market import MarketSearchHitOut, StationMarketOut

logger = logging.getLogger(__name__)

router = APIRouter(tags=["market"])


@router.get(
    "/stations/{market_id}",
    response_model=Item[StationMarketOut],
    summary="One station and its full commodity table",
)
async def read_station(
    market_id: int,
    identity: ReadIdentity,
    entry: ScopedSquadron,
    db: DbSession,
) -> Item[StationMarketOut]:
    """`FR-MKT-04`. A station outside the caller's tenancy is not found.

    `404`, never `403` — a 403 would confirm that the station exists and
    has data (`FR-TEN-02`). A station whose `system_address` is null cannot
    be tenancy-checked at all and is visible to a global admin only, which
    is the same rule the page applies.
    """
    station = await queries.load_station(db, market_id)
    if station is None:
        raise not_found("No such station.")

    if not identity.principal.is_global_admin:
        visible = await visible_systems(db, identity, entry)
        if station.system_address is None or station.system_address not in visible:
            raise not_found("No such station.")

    state = await queries.load_market_state(db, market_id)
    lines = await queries.load_market_lines(db, market_id) if state else []

    return Item(
        data=StationMarketOut.build(station, state, lines),
        meta=Meta(squadron=entry.squadron.slug),
    )


@router.get(
    "/market/search",
    response_model=Page[MarketSearchHitOut],
    summary="Who buys or sells a commodity, across monitored systems",
)
async def search_market(
    identity: ReadIdentity,
    entry: ScopedSquadron,
    db: DbSession,
    commodity: Annotated[
        int | None, Query(description="The game's commodity id. Preferred over `q`.")
    ] = None,
    q: Annotated[
        str | None,
        Query(
            description=(
                "Commodity name or symbol, for convenience. A term matching "
                "more than one commodity is refused with the candidates."
            )
        ),
    ] = None,
    mode: Annotated[
        SearchMode,
        Query(
            description=(
                "What the *pilot* does. `sell` finds somewhere to sell to "
                "(high `sell_price`, demand > 0); `buy` finds somewhere to "
                "buy from (low `buy_price`, stock > 0)."
            )
        ),
    ] = "sell",
    min_pad: Annotated[
        PadSize, Query(description="Smallest landing pad that must be available.")
    ] = "any",
    max_age_hours: Annotated[
        int | None, Query(ge=1, description="Ignore snapshots older than this.")
    ] = None,
    include_carriers: Annotated[
        bool, Query(description="Include fleet carrier markets (`FR-MKT-03`).")
    ] = False,
    limit: Annotated[int | None, Query(ge=1, le=MAX_LIMIT)] = None,
) -> Page[MarketSearchHitOut]:
    commodity_id = commodity
    if commodity_id is None:
        if not q or not q.strip():
            raise validation_failed("Give either `commodity` (an id) or `q` (a name).")
        matches = await queries.find_commodities(db, q)
        if not matches:
            raise not_found(f"No commodity matches {q!r}.")
        if len(matches) > 1:
            # The id is the key, so the only honest answer to an ambiguous
            # term is the list of keys it could mean (domain rule 11).
            raise validation_failed(
                f"{q!r} matches {len(matches)} commodities. Retry with "
                f"`commodity=<id>`.",
                candidates=[
                    {
                        "commodity_id": match.id,
                        "symbol": match.symbol,
                        "name": match.name,
                        "category": match.category,
                    }
                    for match in matches
                ],
            )
        commodity_id = matches[0].id
    elif await queries.load_commodity(db, commodity_id) is None:
        raise not_found("No such commodity.")

    visible = await visible_systems(db, identity, entry)
    hits = await queries.search_commodity(
        db,
        commodity_id=commodity_id,
        mode=mode,
        visible_systems=visible,
        include_carriers=include_carriers,
        min_pad=min_pad,
        max_age_hours=max_age_hours,
        limit=clamp_limit(limit),
    )

    # One page, no cursor: the result is already ordered by price and capped
    # at `limit`, and page two of "where to sell platinum" is a worse answer
    # than page one — nobody flies to the hundredth-best price.
    return Page(
        data=[MarketSearchHitOut.from_hit(hit) for hit in hits],
        meta=Meta(squadron=entry.squadron.slug),
    )


__all__ = ["router"]
