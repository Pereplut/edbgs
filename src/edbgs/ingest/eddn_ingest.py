"""Ingesting one EDDN message.

`D-07` is the point: "Single parser, three entry points (upload, plugin,
EDDN)". This module is the EDDN entry point, and it runs the *same* stages
as the upload path — galaxy gate, whitelist/strip, monitoring filter, dedup,
derive — so a parser fix reaches all three at once.

Three things differ from a journal file, and only three:

1. **There is no CMDR.** The uploader is a stranger, and their `uploaderID`
   is used for deduplication only, never stored (03-ARCHITECTURE.md Stage
   1). Rows land with `cmdr_id = NULL`.
2. **There is no timeline, and none is needed.** EDDN `journal/1` messages
   carry `StarSystem` and `SystemAddress` inline, so Stage 3's context
   resolution has nothing to resolve — and could not resolve it anyway,
   because there is no per-CMDR history for somebody else's commander.
3. **`source = eddn`, rank 2.** Below a first-party journal and above EDSM
   (`D-02`). A journal observation and an EDDN one for the same cell are
   both retained; the resolver picks (`FR-BGS-09`).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.bgs.conflicts import record_event_conflicts
from edbgs.eddn.schemas import EddnMessage
from edbgs.ingest import partitions
from edbgs.ingest.dedup import dedup_hash
from edbgs.ingest.derive import (
    PARSER_VERSION,
    FactionCache,
    presence_rows_from,
    upsert_star_system,
    upsert_station,
)
from edbgs.ingest.events import PositionEvent
from edbgs.ingest.galaxy_gate import classify
from edbgs.ingest.whitelist import PRESENCE_EVENTS, is_whitelisted, strip_payload
from edbgs.models.enums import SOURCE_RANK, ObservationSource
from edbgs.models.galaxy import PresenceObservation
from edbgs.models.ingest import RawEvent

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class MessageOutcome:
    """Why a message was or was not stored. Counted, not logged per message."""

    stored: bool
    reason: str

    # Reasons, as counter keys. The relay carries millions of messages a day
    # and logging each rejection would be its own outage.
    NOT_LIVE = "not_live"
    NOT_WHITELISTED = "not_whitelisted"
    NOT_MONITORED = "not_monitored"
    NO_SYSTEM = "no_system"
    DUPLICATE = "duplicate"
    STORED = "stored"
    UNPARSEABLE = "unparseable"


async def ingest_eddn_message(
    session: AsyncSession,
    message: EddnMessage,
    *,
    monitored: set[int],
) -> MessageOutcome:
    """Run one `journal/1` message through the pipeline.

    Returns an outcome rather than raising: a message the relay carried is
    not this project's problem to be correct, and one bad one must not stop
    the loop.
    """
    event_name = message.event
    if not event_name:
        return MessageOutcome(False, MessageOutcome.UNPARSEABLE)

    # --- Stage 1b: galaxy gate, before anything else (`FR-ING-15`, `D-13`)
    verdict = classify(message.game_version)
    if not verdict.is_live:
        # Counted in metrics rather than logged per message, exactly as
        # 03-ARCHITECTURE.md Stage 1b requires.
        return MessageOutcome(False, MessageOutcome.NOT_LIVE)

    # --- Stage 4: whitelist ----------------------------------------------
    if not is_whitelisted(event_name):
        return MessageOutcome(False, MessageOutcome.NOT_WHITELISTED)

    # --- Stage 5: monitoring filter --------------------------------------
    system_address = message.system_address
    if system_address is None:
        return MessageOutcome(False, MessageOutcome.NO_SYSTEM)
    if system_address not in monitored:
        return MessageOutcome(False, MessageOutcome.NOT_MONITORED)

    try:
        event = PositionEvent.model_validate(message.message)
    except ValueError:
        return MessageOutcome(False, MessageOutcome.UNPARSEABLE)

    await partitions.ensure_partition(session, event.timestamp)

    clean_payload = strip_payload(dict(message.message))
    # The uploader id is part of the key and nothing else: two commanders
    # docking together produce identical payloads, and those are two
    # observations rather than one. It is never written to a column.
    digest = dedup_hash(
        fid=f"eddn:{message.uploader_id}",
        timestamp=event.timestamp,
        event=event_name,
        payload=clean_payload,
    )

    statement = (
        pg_insert(RawEvent)
        .values(
            cmdr_id=None,
            event=event_name,
            timestamp=event.timestamp,
            system_address=system_address,
            market_id=event.market_id,
            payload=clean_payload,
            journal_file_id=None,
            source=ObservationSource.eddn,
            game_version=verdict.game_version,
            dedup_hash=digest,
            context_resolved=True,
            parser_version=PARSER_VERSION,
        )
        .on_conflict_do_nothing(constraint="uq_raw_event_dedup_hash_timestamp")
        .returning(RawEvent.id)
    )
    raw_event_id = (await session.execute(statement)).scalar_one_or_none()
    if raw_event_id is None:
        return MessageOutcome(False, MessageOutcome.DUPLICATE)

    if event_name in PRESENCE_EVENTS:
        await _derive(session, event, game_version=verdict.game_version)

    return MessageOutcome(True, MessageOutcome.STORED)


async def _derive(
    session: AsyncSession, event: PositionEvent, *, game_version: str | None
) -> int:
    """Write the system, station and presence rows for one message."""
    factions = FactionCache()
    faction_ids: dict[str, int] = {}
    for presence in event.factions:
        faction_id = await factions.id_for(session, presence.name)
        if faction_id is not None:
            faction_ids[presence.name] = faction_id

    controlling_name = event.controlling_faction_name
    controlling_id = (
        await factions.id_for(session, controlling_name) if controlling_name else None
    )
    await upsert_star_system(
        session, event, controlling_faction_id=controlling_id, observed_at=event.timestamp
    )

    station_faction_id = None
    if event.station_faction is not None and event.station_faction.name:
        station_faction_id = await factions.id_for(session, event.station_faction.name)
    await upsert_station(
        session,
        event,
        controlling_faction_id=station_faction_id,
        observed_at=event.timestamp,
    )

    # `FR-BGS-02`: EDDN carries `Conflicts[]` on the same messages, which is
    # what keeps a war visible in a system nobody in the squadron visited.
    await record_event_conflicts(
        session, event, factions=factions, source=ObservationSource.eddn
    )

    rows = presence_rows_from(event, faction_ids)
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
            "observed_at": event.timestamp,
            "source": ObservationSource.eddn,
            "source_rank": SOURCE_RANK[ObservationSource.eddn],
            "game_version": game_version,
            "cmdr_id": None,
            "journal_file_id": None,
            "parser_version": PARSER_VERSION,
        }
        for row in rows
    ]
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
