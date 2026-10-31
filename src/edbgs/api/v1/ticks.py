"""Tick list and per-tick attribution.

Implements FR-API-01 over two rows of 05-API.md's read table:
`GET /ticks?from&to` ("includes `source` and `confidence`") and
`GET /ticks/{id}/attribution?system&faction` ("observed delta, explained,
residual").

Both carry the framing the numbers need rather than leaving a client to
supply its own:

- every tick says whether it is provisional and which signal produced it,
  because an inferred window is a bound and an `api_confirmed` one is an
  agreement with the community detector (`D-35`) — a client plotting an
  inferred boundary as exact would be drawing precision the data does not
  have;
- every attribution row keeps `explained_score` separate from
  `observed_delta` and `residual`, because the first is ordinal and the
  others are influence units (`FR-ATR-08`, domain rule 8, `D-29`). Nothing
  here converts between them, and no field invites a client to.
"""

from __future__ import annotations

import logging
from datetime import datetime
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
from edbgs.auth.errors import not_found, validation_failed
from edbgs.bgs import panels
from edbgs.models.bgs import Tick
from edbgs.schemas.api import Meta, Page
from edbgs.schemas.api_bgs import AttributionOut, TickOut

logger = logging.getLogger(__name__)

router = APIRouter(tags=["ticks"])


@router.get(
    "/ticks",
    response_model=Page[TickOut],
    summary="Detected ticks, newest first",
)
async def list_ticks(
    identity: ReadIdentity,
    entry: ScopedSquadron,
    db: DbSession,
    from_: Annotated[
        datetime | None,
        Query(alias="from", description="Only ticks whose window ends at or after this."),
    ] = None,
    to: Annotated[
        datetime | None,
        Query(description="Only ticks whose window starts at or before this."),
    ] = None,
    limit: Annotated[int | None, Query(ge=1, le=MAX_LIMIT)] = None,
    cursor: Annotated[str | None, Query()] = None,
) -> Page[TickOut]:
    """Ticks are global, not squadron-scoped.

    A tick is a property of the galaxy — the BGS recalculates for everyone
    at once — so there is nothing to filter by tenancy here. What *is*
    squadron-scoped is everything a tick is read against: the presences, the
    activity and the attribution, each of which applies its own filter.
    """
    page_size = clamp_limit(limit)
    before_id = cursor_int(decode_cursor(cursor), "tick_id")

    if from_ is not None and to is not None and from_ > to:
        raise validation_failed("`from` is after `to`.")

    statement = select(Tick).order_by(Tick.window_start.desc()).limit(page_size)
    if from_ is not None:
        statement = statement.where(Tick.window_end >= from_)
    if to is not None:
        statement = statement.where(Tick.window_start <= to)
    if before_id is not None:
        # Newest first, so the next page is *older* ticks.
        anchor = await db.get(Tick, before_id)
        if anchor is None:
            raise validation_failed("`cursor` is not a cursor this server issued.")
        statement = statement.where(Tick.window_start < anchor.window_start)

    rows = list((await db.execute(statement)).scalars().all())
    data = [TickOut.from_row(row) for row in rows]
    return Page(
        data=data,
        next_cursor=(
            encode_cursor({"tick_id": data[-1].id})
            if data and len(data) == page_size
            else None
        ),
        meta=Meta(squadron=entry.squadron.slug),
    )


@router.get(
    "/ticks/{tick_id}/attribution",
    response_model=Page[AttributionOut],
    summary="Observed delta, explained score and residual for one tick",
)
async def read_attribution(
    tick_id: int,
    identity: ReadIdentity,
    entry: ScopedSquadron,
    db: DbSession,
    system: Annotated[
        int | None, Query(description="Restrict to one `SystemAddress`.")
    ] = None,
    faction: Annotated[int | None, Query(description="Restrict to one faction id.")] = None,
) -> Page[AttributionOut]:
    """`FR-ATR-07`, scoped to the systems this squadron may see.

    A tick with no recorded activity in a cell still has a row: the full
    observed movement appears as residual, which is 06-PLAN.md's Phase 6
    criterion ("shows the full delta as residual, labelled as
    unaccounted") and is the honest answer rather than an empty page.
    """
    if await db.get(Tick, tick_id) is None:
        raise not_found("No such tick.")

    visible = await visible_systems(db, identity, entry)
    if system is not None:
        if system not in visible and not identity.principal.is_global_admin:
            raise not_found("No such monitored system.")
        visible = {system}

    panel = await panels.panel_for_tick(db, tick_id=tick_id, system_addresses=visible)
    rows = AttributionOut.from_panel(panel)
    if faction is not None:
        rows = [row for row in rows if row.faction_id == faction]

    # One page: an attribution panel is bounded by the squadron's monitored
    # systems times the factions in them, which `NFR-PERF-01` already caps.
    return Page(data=rows, meta=Meta(squadron=entry.squadron.slug))


__all__ = ["router"]
