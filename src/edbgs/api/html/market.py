"""Station and commodity-search pages.

Implements FR-MKT-03/04/05 and `UC-10`. 05-API.md routes:
`GET /stations/{market_id}`, `GET /market`.

Squadron context follows 05-API.md "Auth", exactly as the system pages do:
`?squadron=<slug>`, falling back to the caller's default, and a station in a
system the caller's squadron does not monitor is **not found** rather than
forbidden — a 403 would confirm that the station exists and has data
(`FR-TEN-02`).

A station whose `system_address` is null cannot be tenancy-checked at all:
`Market.json` carries a system *name* and no key, so a market for a system
we have never seen has nowhere to be placed (`edbgs.market.ingest`). Those
are visible to a global admin only. The alternative — showing them to
everybody because they belong to nobody — is a tenancy hole that would open
the moment a pilot uploaded a market from outside the squadron's space.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from edbgs.api.html.templating import render_page
from edbgs.auth.dependencies import (
    CurrentPrincipal,
    DbSession,
    OptionalSession,
    SettingsDep,
    resolve_squadron,
)
from edbgs.auth.errors import not_found
from edbgs.bgs import presence as bgs
from edbgs.market import queries
from edbgs.market.queries import PadSize, SearchMode
from edbgs.views.market import (
    CommodityOptionView,
    MarketLineView,
    SearchRowView,
    StationMarketView,
)

logger = logging.getLogger(__name__)

router = APIRouter()

def _as_mode(value: str) -> SearchMode:
    """Query string to search mode, defaulting to selling.

    Written as a total function rather than a membership test so the literal
    type is narrowed by the return statements themselves — a `str` checked
    against a set is still a `str` to the type checker, and papering over
    that with an ignore would be exactly the thing CLAUDE.md asks for a
    reason about.
    """
    return "buy" if value == "buy" else "sell"


def _as_pad(value: str) -> PadSize:
    """Query string to minimum pad size, defaulting to no filter."""
    if value == "large":
        return "large"
    if value == "medium":
        return "medium"
    if value == "small":
        return "small"
    return "any"


@router.get("/stations/{market_id}", response_class=HTMLResponse)
async def station_page(
    request: Request,
    market_id: int,
    settings: SettingsDep,
    db: DbSession,
    principal: CurrentPrincipal,
    session: OptionalSession,
    squadron: str | None = None,
) -> HTMLResponse:
    """One station and its full commodity table (`FR-MKT-04`).

    Staleness is shown per station rather than per row, because a market is
    captured as a whole: every line in it is exactly as old as the snapshot.
    """
    entry = resolve_squadron(principal, squadron)

    station = await queries.load_station(db, market_id)
    if station is None:
        raise not_found("No such station.")

    if not principal.is_global_admin:
        visible = await bgs.monitored_system_addresses(db, entry.squadron.id)
        if station.system_address is None or station.system_address not in visible:
            raise not_found("No such station.")

    state = await queries.load_market_state(db, market_id)
    lines = await queries.load_market_lines(db, market_id) if state else []

    system = (
        await bgs.load_system(db, station.system_address)
        if station.system_address is not None
        else None
    )

    return render_page(
        request,
        "station.html",
        settings,
        title=station.name,
        principal=principal,
        session=session,
        active_slug=entry.squadron.slug,
        squadron_slug=entry.squadron.slug,
        station=StationMarketView.from_rows(station, state),
        system_name=system.name if system else None,
        lines=[MarketLineView.from_line(line) for line in lines],
    )


@router.get("/market", response_class=HTMLResponse)
async def market_search(
    request: Request,
    settings: SettingsDep,
    db: DbSession,
    principal: CurrentPrincipal,
    session: OptionalSession,
    squadron: str | None = None,
    q: str = "",
    commodity: int | None = None,
    mode: str = "sell",
    min_pad: str = "any",
    max_age_hours: int | None = None,
    include_carriers: bool = False,
) -> HTMLResponse:
    """Commodity search across the squadron's monitored systems (`FR-MKT-05`).

    A term matching several commodities renders the choice rather than
    picking one: "metals" matches every commodity in that category, and
    guessing between them would send a pilot to the wrong station. A term
    matching exactly one goes straight to its results.
    """
    entry = resolve_squadron(principal, squadron)

    search_mode = _as_mode(mode)
    pad = _as_pad(min_pad)

    visible = await bgs.monitored_system_addresses(
        db, None if principal.is_global_admin else entry.squadron.id
    )

    options: list[CommodityOptionView] = []
    rows: list[SearchRowView] = []
    chosen_id = commodity
    chosen_name: str | None = None

    if chosen_id is None and q.strip():
        matches = await queries.find_commodities(db, q)
        if len(matches) == 1:
            chosen_id = matches[0].id
        else:
            options = [
                CommodityOptionView(
                    commodity_id=match.id,
                    symbol=match.symbol,
                    display_name=match.name or match.symbol,
                    category=match.category,
                    is_rare=match.is_rare,
                )
                for match in matches
            ]

    if chosen_id is not None:
        chosen = await queries.load_commodity(db, chosen_id)
        if chosen is None:
            raise not_found("No such commodity.")
        chosen_name = chosen.name or chosen.symbol
        hits = await queries.search_commodity(
            db,
            commodity_id=chosen_id,
            mode=search_mode,
            visible_systems=visible,
            include_carriers=include_carriers,
            min_pad=pad,
            max_age_hours=max_age_hours,
        )
        rows = [SearchRowView.from_hit(hit) for hit in hits]

    return render_page(
        request,
        "market.html",
        settings,
        title="Commodity search",
        principal=principal,
        session=session,
        active_slug=entry.squadron.slug,
        squadron_slug=entry.squadron.slug,
        q=q,
        mode=search_mode,
        min_pad=pad,
        max_age_hours=max_age_hours,
        include_carriers=include_carriers,
        options=options,
        rows=rows,
        chosen_id=chosen_id,
        chosen_name=chosen_name,
        searched=chosen_id is not None,
        monitored_count=len(visible),
    )
