"""The ingestion pipeline: one file in, counted results out.

Implements the six stages of 03-ARCHITECTURE.md "Ingestion pipeline" for the
journal entry point, and with it FR-ING-01/02/08/09/10/11/13/15 and
NFR-PRIV-01/02.

    normalise -> galaxy gate -> dedup -> context -> whitelist ->
    monitoring filter -> store -> derive

The order is not arbitrary and is worth restating where it is implemented:

- the **galaxy gate runs first**, on the file, because a Legacy row written
  into Live history is invisible afterwards (`FR-ING-15`, `D-13`);
- **context resolution precedes the monitoring filter**, because most action
  events carry no system and would otherwise all be discarded as
  "unmonitored" (`AS-03`);
- **position events bypass the monitoring filter** into a four-column
  timeline, because a jump through an unmonitored system determines where
  everything after it happened (`NFR-PRIV-02`, `D-09`).

Nothing here commits. The caller owns the transaction, so a file is ingested
completely or not at all.
"""

from __future__ import annotations

import json
import logging
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.bgs.conflicts import record_event_conflicts
from edbgs.ingest import partitions
from edbgs.ingest.activity import DerivedActivity, derive_activities, write_activities
from edbgs.ingest.context import ContextResolver, LocationFix, TimelineWriter, backfill_unresolved
from edbgs.ingest.dedup import dedup_hash, file_sha256
from edbgs.ingest.derive import (
    PARSER_VERSION,
    FactionCache,
    presence_rows_from,
    upsert_star_system,
    upsert_station,
    write_presences,
)
from edbgs.ingest.events import CommanderEvent, Fileheader, JournalEvent, PositionEvent, parse_event
from edbgs.ingest.galaxy_gate import GalaxyGateError, require_live
from edbgs.ingest.missions import record_accepted, record_resolution
from edbgs.ingest.monitoring import get_monitored_systems
from edbgs.ingest.whitelist import (
    EXPLICITLY_DROPPED,
    IDENTITY_EVENTS,
    POSITION_EVENTS,
    PRESENCE_EVENTS,
    is_whitelisted,
    strip_payload,
)
from edbgs.logging import log_extra
from edbgs.models.enums import (
    ActivityType,
    ActivityUnit,
    JournalFileStatus,
    JournalSource,
    MissionState,
    ObservationSource,
)
from edbgs.models.identity import Cmdr
from edbgs.models.ingest import JournalFile, RawEvent

logger = logging.getLogger(__name__)

# Events stamped more than this far ahead of ingest are flagged and excluded
# from tick assignment (03-ARCHITECTURE.md "Failure modes": clock skew).
CLOCK_SKEW_TOLERANCE = timedelta(hours=1)


@dataclass
class FileResult:
    """What happened to one file, as the upload page reports it (`FR-ING-04`)."""

    filename: str
    status: JournalFileStatus
    events_read: int = 0
    events_stored: int = 0
    events_duplicate: int = 0
    events_discarded: int = 0
    events_unknown: int = 0
    events_backfilled: int = 0
    malformed_lines: int = 0
    presences_written: int = 0
    activities_written: int = 0
    missions_touched: int = 0
    conflicts_recorded: int = 0
    error: str | None = None
    journal_file_id: int | None = None
    unknown_event_names: list[str] = field(default_factory=list)
    # Set by the market path (Phase 7), which counts commodity lines rather
    # than events and therefore cannot be summarised by the journal
    # counters. When present it *is* the summary the pilot reads.
    note: str | None = None

    def as_progress(self) -> dict[str, object]:
        return {
            "filename": self.filename,
            "status": self.status.value,
            "events_read": self.events_read,
            "events_stored": self.events_stored,
            "events_duplicate": self.events_duplicate,
            "events_discarded": self.events_discarded,
            "events_unknown": self.events_unknown,
            "events_backfilled": self.events_backfilled,
            "malformed_lines": self.malformed_lines,
            "presences_written": self.presences_written,
            "activities_written": self.activities_written,
            "missions_touched": self.missions_touched,
            "conflicts_recorded": self.conflicts_recorded,
            "error": self.error,
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class ParsedFile:
    """A journal decoded into events, before anything is stored."""

    header: Fileheader | None
    fid: str | None
    cmdr_name: str | None
    events: list[JournalEvent]
    payloads: list[dict[str, object]]
    malformed_lines: int
    unknown: Counter[str]


def parse_lines(data: bytes) -> ParsedFile:
    """Stage 1 — normalise. Decode a file into events without touching the DB.

    A malformed line is skipped and counted; the file continues
    (`FR-ING-13`). An unknown event name is counted and kept — it still has a
    timestamp and may still be whitelisted in a later parser version.
    """
    header: Fileheader | None = None
    fid: str | None = None
    cmdr_name: str | None = None
    events: list[JournalEvent] = []
    payloads: list[dict[str, object]] = []
    malformed = 0
    unknown: Counter[str] = Counter()

    for raw_line in data.decode("utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            malformed += 1
            continue
        if not isinstance(payload, dict):
            malformed += 1
            continue

        try:
            event = parse_event(payload)
        except ValueError:
            malformed += 1
            continue

        if event.event == "Fileheader" and header is None:
            try:
                header = Fileheader.model_validate(payload)
            except ValueError:
                malformed += 1
                continue

        if isinstance(event, CommanderEvent):
            fid = event.fid or fid
            cmdr_name = event.name or cmdr_name

        # "Unknown" means *unrecognised*, not merely unstored. An event on
        # the explicitly-dropped list (`ReceiveText`, `Materials`, `Cargo`, …)
        # is a known event we choose not to keep, and reporting 227 "unknown
        # events" for a file that contained none would make the counter
        # useless for spotting an actual new event name (`FR-ING-13`).
        if not is_whitelisted(event.event) and event.event not in EXPLICITLY_DROPPED:
            unknown[event.event] += 1

        events.append(event)
        payloads.append(payload)

    return ParsedFile(
        header=header,
        fid=fid,
        cmdr_name=cmdr_name,
        events=events,
        payloads=payloads,
        malformed_lines=malformed,
        unknown=unknown,
    )


async def get_or_create_cmdr(session: AsyncSession, fid: str, name: str | None) -> Cmdr:
    """Find the CMDR row for `fid`, refreshing the display name.

    Keyed on FID because names change and are not unique; the name is
    refreshed from journals (`FR-AUTH-05`) and is display only.
    """
    cmdr = (
        await session.execute(select(Cmdr).where(Cmdr.fid == fid))
    ).scalar_one_or_none()
    now = datetime.now(UTC)
    if cmdr is None:
        cmdr = Cmdr(fid=fid, name=name, name_updated_at=now if name else None, last_seen_at=now)
        session.add(cmdr)
        await session.flush()
        return cmdr

    if name and cmdr.name != name:
        cmdr.name = name
        cmdr.name_updated_at = now
    cmdr.last_seen_at = now
    return cmdr


async def ingest_journal_file(
    session: AsyncSession,
    *,
    filename: str,
    data: bytes,
    uploaded_by: int | None,
    cmdr: Cmdr,
    ingest_job_id: int | None = None,
    source: JournalSource = JournalSource.upload,
    redis: Redis | None = None,
) -> FileResult:
    """Ingest one journal file. Returns per-file counts (`FR-ING-04`).

    The caller has already checked the size cap and resolved the CMDR
    binding; this function owns everything from the galaxy gate onwards.
    """
    parsed = parse_lines(data)
    result = FileResult(
        filename=filename,
        status=JournalFileStatus.done,
        events_read=len(parsed.events),
        malformed_lines=parsed.malformed_lines,
        events_unknown=sum(parsed.unknown.values()),
        unknown_event_names=sorted(parsed.unknown),
    )

    # --- Stage 1b: galaxy gate, on the file, before anything else ---------
    header = parsed.header
    try:
        game_version = require_live(header.gameversion if header else None)
    except GalaxyGateError as exc:
        result.status = JournalFileStatus.rejected
        result.error = exc.reason
        await _record_file(
            session,
            result=result,
            cmdr=cmdr,
            header=header,
            filename=filename,
            data=data,
            uploaded_by=uploaded_by,
            ingest_job_id=ingest_job_id,
            source=source,
            game_version=exc.game_version,
        )
        logger.info(
            "ingest.file_rejected",
            extra=log_extra(filename=filename, reason="galaxy_gate", version=exc.game_version),
        )
        return result

    journal_file = await _record_file(
        session,
        result=result,
        cmdr=cmdr,
        header=header,
        filename=filename,
        data=data,
        uploaded_by=uploaded_by,
        ingest_job_id=ingest_job_id,
        source=source,
        game_version=game_version,
    )
    result.journal_file_id = journal_file.id

    if not parsed.events:
        # A header-only or empty file is a normal outcome, not an error
        # (`UC-01` 5b).
        await _finalise_file(session, journal_file, result)
        return result

    stamps = [event.timestamp for event in parsed.events]
    await partitions.ensure_partitions_for(session, stamps)

    resolver = await ContextResolver.load(session, cmdr.id, min(stamps), max(stamps))
    timeline = TimelineWriter.for_cmdr(cmdr.id)
    monitored = await get_monitored_systems(session, redis)
    factions = FactionCache()
    now = datetime.now(UTC)

    for event, payload in zip(parsed.events, parsed.payloads, strict=True):
        await _ingest_one(
            session,
            event=event,
            payload=payload,
            cmdr=cmdr,
            journal_file=journal_file,
            game_version=game_version,
            resolver=resolver,
            timeline=timeline,
            monitored=monitored,
            factions=factions,
            result=result,
            now=now,
        )

    await timeline.flush(session)
    # A file uploaded out of order can place events an earlier upload could
    # not (03-ARCHITECTURE.md Stage 3), which is what makes reverse-order
    # uploads converge — and is where the deferred monitoring filter runs.
    placed, removed = await backfill_unresolved(session, cmdr.id, monitored)
    result.events_backfilled = placed
    # Removed by the deferred filter: they were stored pending placement and
    # turned out to be outside the monitored set, so they count as discarded
    # rather than stored.
    result.events_stored -= removed
    result.events_discarded += removed
    await _finalise_file(session, journal_file, result)
    return result


async def _ingest_one(
    session: AsyncSession,
    *,
    event: JournalEvent,
    payload: dict[str, object],
    cmdr: Cmdr,
    journal_file: JournalFile,
    game_version: str,
    resolver: ContextResolver,
    timeline: TimelineWriter,
    monitored: set[int],
    factions: FactionCache,
    result: FileResult,
    now: datetime,
) -> None:
    """Stages 3-6 for a single event."""
    is_position = event.event in POSITION_EVENTS

    # --- Stage 3: context -------------------------------------------------
    system_address: int | None = None
    market_id: int | None = None

    if event.event in IDENTITY_EVENTS:
        # A `Fileheader` or `Commander` is not a located event: it says who
        # is playing, not where. Resolving one against the timeline would
        # give it whatever system the commander happened to be in, which
        # depends on which files have been uploaded — and that is exactly
        # the order-dependence the timeline exists to remove (`FR-ING-09`).
        # `context_resolved` is true because there is nothing to resolve.
        await _store_event(
            session,
            event=event,
            payload=payload,
            cmdr=cmdr,
            journal_file=journal_file,
            game_version=game_version,
            system_address=None,
            market_id=None,
            context_resolved=True,
            result=result,
        )
        return
    if isinstance(event, PositionEvent):
        system_address = event.system_address
        market_id = event.market_id
        if system_address is not None or market_id is not None:
            timeline.record(event.timestamp, system_address, market_id)
            resolver.add(
                LocationFix(
                    at=event.timestamp,
                    system_address=system_address,
                    market_id=market_id,
                )
            )

    context_resolved = system_address is not None
    if system_address is None:
        preceding = resolver.at(event.timestamp)
        if preceding is not None and preceding.system_address is not None:
            system_address = preceding.system_address
            if market_id is None:
                market_id = preceding.market_id
            context_resolved = True

    # --- Stage 4: whitelist ----------------------------------------------
    if not is_whitelisted(event.event):
        result.events_discarded += 1
        return

    # --- Stage 5: monitoring filter --------------------------------------
    # Three cases, and the middle one is the one that makes reverse-order
    # uploads work at all:
    #
    # - identity events carry no system and are never filtered — dropping
    #   them would discard the FID binding the file depends on;
    # - an event that cannot be placed *yet* is stored unresolved, because
    #   the file that establishes where the commander was may not have been
    #   uploaded (03-ARCHITECTURE.md Stage 3: "stored with
    #   `system_address = NULL` and `context_resolved = false`, and a later
    #   backfill pass re-resolves it"). `backfill_unresolved` then places it
    #   or removes it, so the filter is deferred rather than skipped;
    # - anything placed outside the monitored set is dropped (`FR-ING-10`).
    #   For a position event the timeline row still stands; the payload does
    #   not (`NFR-PRIV-02`).
    if system_address is not None and system_address not in monitored:
        result.events_discarded += 1
        return
    if system_address is None and is_position:
        # A position event with no system anywhere is context only: the
        # timeline row above is the whole of what it contributes.
        result.events_discarded += 1
        return

    if event.timestamp > now + CLOCK_SKEW_TOLERANCE:
        logger.warning(
            "ingest.clock_skew",
            extra={"cmdr_id": cmdr.id, "event": event.event, "timestamp": str(event.timestamp)},
        )

    # --- Store ------------------------------------------------------------
    raw_event_id = await _store_event(
        session,
        event=event,
        payload=payload,
        cmdr=cmdr,
        journal_file=journal_file,
        game_version=game_version,
        system_address=system_address,
        market_id=market_id,
        context_resolved=context_resolved,
        result=result,
    )
    if raw_event_id is None:
        return

    # --- Stage 6: derive --------------------------------------------------
    await derive_stored_event(
        session,
        event=event,
        payload=payload,
        cmdr=cmdr,
        journal_file=journal_file,
        game_version=game_version,
        system_address=system_address,
        market_id=market_id,
        factions=factions,
        raw_event_id=raw_event_id,
        result=result,
    )


async def derive_stored_event(
    session: AsyncSession,
    *,
    event: JournalEvent,
    payload: dict[str, object],
    cmdr: Cmdr,
    journal_file: JournalFile,
    game_version: str,
    system_address: int | None,
    market_id: int | None,
    factions: FactionCache,
    raw_event_id: int,
    result: FileResult,
) -> None:
    """Stage 6 alone, for an event that is already stored.

    Public because reprocessing (`FR-ING-14`, `edbgs.ingest.reprocess`) is
    exactly this stage run again over retained `raw_event` rows: Stages 1-5
    already happened and their results are *on the row* - the stripped
    payload, and the `system_address` / `market_id` the context resolver
    settled. Re-resolving context during a reprocess would be wrong as well
    as wasteful, because the timeline has grown since, and `FR-ING-09`'s
    order-independence guarantee is that a row's context is whatever the
    timeline said at its own timestamp.
    """
    if isinstance(event, PositionEvent) and event.event in PRESENCE_EVENTS:
        await _derive_presence(
            session,
            event=event,
            cmdr=cmdr,
            journal_file=journal_file,
            game_version=game_version,
            factions=factions,
            raw_event_id=raw_event_id,
            result=result,
        )
        return

    await _derive_actions(
        session,
        event=event,
        payload=payload,
        cmdr=cmdr,
        journal_file=journal_file,
        system_address=system_address,
        market_id=market_id,
        factions=factions,
        raw_event_id=raw_event_id,
        result=result,
    )


async def _store_event(
    session: AsyncSession,
    *,
    event: JournalEvent,
    payload: dict[str, object],
    cmdr: Cmdr,
    journal_file: JournalFile,
    game_version: str,
    system_address: int | None,
    market_id: int | None,
    context_resolved: bool,
    result: FileResult,
) -> int | None:
    """Write one `raw_event`, or count it as a duplicate. Returns its id.

    Stripping happens here, on the way in — credits never reach the database,
    "not even inside a raw payload" (CLAUDE.md domain rule 6).
    """
    clean_payload = strip_payload(dict(payload))
    digest = dedup_hash(
        fid=cmdr.fid, timestamp=event.timestamp, event=event.event, payload=clean_payload
    )

    statement = (
        pg_insert(RawEvent)
        .values(
            cmdr_id=cmdr.id,
            event=event.event,
            timestamp=event.timestamp,
            system_address=system_address,
            market_id=market_id,
            payload=clean_payload,
            journal_file_id=journal_file.id,
            source=ObservationSource.journal,
            game_version=game_version,
            dedup_hash=digest,
            context_resolved=context_resolved,
            parser_version=PARSER_VERSION,
        )
        .on_conflict_do_nothing(constraint="uq_raw_event_dedup_hash_timestamp")
        .returning(RawEvent.id)
    )
    raw_event_id = (await session.execute(statement)).scalar_one_or_none()

    if raw_event_id is None:
        # Already stored: a re-upload, a plugin retry, or an overlapping
        # batch. Idempotent by construction (`FR-ING-08`).
        result.events_duplicate += 1
        return None

    result.events_stored += 1
    return int(raw_event_id)


MISSION_RESOLUTIONS: dict[str, MissionState] = {
    "MissionCompleted": MissionState.completed,
    "MissionFailed": MissionState.failed,
    "MissionAbandoned": MissionState.abandoned,
}

MISSION_ACTIVITY: dict[MissionState, ActivityType] = {
    MissionState.completed: ActivityType.mission_completed,
    MissionState.failed: ActivityType.mission_failed,
    MissionState.abandoned: ActivityType.mission_abandoned,
}


async def _derive_actions(
    session: AsyncSession,
    *,
    event: JournalEvent,
    payload: dict[str, object],
    cmdr: Cmdr,
    journal_file: JournalFile,
    system_address: int | None,
    market_id: int | None,
    factions: FactionCache,
    raw_event_id: int,
    result: FileResult,
) -> None:
    """Stage 6 for mission and action events (`FR-ATR-01/02/03`).

    Missions first, so an activity row produced by a resolution can point at
    the mission it came from.
    """
    name = event.event
    body = dict(payload)
    mission_row_id: int | None = None

    if name == "MissionAccepted":
        mission = await record_accepted(
            session,
            cmdr_id=cmdr.id,
            payload=body,
            system_address=system_address,
            raw_event_id=raw_event_id,
            factions=factions,
        )
        if mission is not None:
            result.missions_touched += 1
        return

    if name in MISSION_RESOLUTIONS:
        state = MISSION_RESOLUTIONS[name]
        mission = await record_resolution(
            session,
            cmdr_id=cmdr.id,
            payload=body,
            state=state,
            system_address=system_address,
            raw_event_id=raw_event_id,
            factions=factions,
        )
        if mission is None:
            return
        result.missions_touched += 1
        mission_row_id = mission.id

        # One activity row for the outcome itself. `FR-ATR-03` puts the
        # effect at the completion timestamp; the per-faction influence lives
        # in `mission_effect`, so the magnitude here is a count of the event,
        # not a second copy of the influence.
        result.activities_written += await write_activities(
            session,
            [
                DerivedActivity(
                    activity_type=MISSION_ACTIVITY[state],
                    unit=ActivityUnit.occurrences,
                    magnitude=1.0,
                    beneficiary_faction_id=(
                        mission.giver_faction_id if state is MissionState.completed else None
                    ),
                    harmed_faction_id=(
                        mission.giver_faction_id if state is not MissionState.completed else None
                    ),
                )
            ],
            cmdr_id=cmdr.id,
            system_address=system_address,
            occurred_at=event.timestamp,
            raw_event_id=raw_event_id,
            journal_file_id=journal_file.id,
            mission_row_id=mission_row_id,
        )
        return

    if name == "Missions":
        # Reconciliation only: "Startup snapshot of Active/Failed/Complete;
        # used to expire stale records, not to create effects"
        # (04-DATA-MODEL.md). Handled by the expiry job, not here.
        return

    rows = await derive_activities(
        session,
        event=name,
        payload=body,
        market_id=market_id,
        factions=factions,
    )
    result.activities_written += await write_activities(
        session,
        rows,
        cmdr_id=cmdr.id,
        system_address=system_address,
        occurred_at=event.timestamp,
        raw_event_id=raw_event_id,
        journal_file_id=journal_file.id,
    )


async def _derive_presence(
    session: AsyncSession,
    *,
    event: PositionEvent,
    cmdr: Cmdr,
    journal_file: JournalFile,
    game_version: str,
    factions: FactionCache,
    raw_event_id: int,
    result: FileResult,
) -> None:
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
        session,
        event,
        controlling_faction_id=controlling_id,
        observed_at=event.timestamp,
    )

    station_faction_id: int | None = None
    if event.station_faction is not None and event.station_faction.name:
        station_faction_id = await factions.id_for(session, event.station_faction.name)
    await upsert_station(
        session,
        event,
        controlling_faction_id=station_faction_id,
        observed_at=event.timestamp,
    )

    rows = presence_rows_from(event, faction_ids)
    result.presences_written += await write_presences(
        session,
        rows,
        observed_at=event.timestamp,
        cmdr_id=cmdr.id,
        journal_file_id=journal_file.id,
        game_version=game_version,
    )

    # `FR-BGS-02`: the same events that carry `Factions[]` carry
    # `Conflicts[]`, so conflicts are derived here rather than in a pass of
    # their own. Nothing else in the file can see them.
    result.conflicts_recorded += await record_event_conflicts(
        session, event, factions=factions, source=ObservationSource.journal
    )


async def _record_file(
    session: AsyncSession,
    *,
    result: FileResult,
    cmdr: Cmdr,
    header: Fileheader | None,
    filename: str,
    data: bytes,
    uploaded_by: int | None,
    ingest_job_id: int | None,
    source: JournalSource,
    game_version: str | None,
) -> JournalFile:
    """Insert or fetch the `journal_file` row for this upload.

    A repeat upload short-circuits to per-event dedup rather than being
    rejected: partial files exist in the wild (03-ARCHITECTURE.md Stage 2).
    """
    values = {
        "cmdr_id": cmdr.id,
        "fileheader_timestamp": header.timestamp if header else None,
        "part": header.part if header else None,
        "filename": filename,
        "sha256": file_sha256(data),
        "size_bytes": len(data),
        "source": source,
        "game_version": game_version,
        "game_build": header.build if header else None,
        "uploaded_by": uploaded_by,
        "ingest_job_id": ingest_job_id,
        "status": result.status,
        "error": result.error,
    }
    statement = (
        pg_insert(JournalFile)
        .values(**values)
        .on_conflict_do_nothing(
            constraint="uq_journal_file_cmdr_id_fileheader_timestamp_part"
        )
        .returning(JournalFile.id)
    )
    new_id = (await session.execute(statement)).scalar_one_or_none()
    if new_id is not None:
        journal_file = await session.get(JournalFile, new_id)
        if journal_file is not None:
            return journal_file

    existing = (
        await session.execute(
            select(JournalFile).where(
                JournalFile.cmdr_id == cmdr.id,
                JournalFile.fileheader_timestamp == values["fileheader_timestamp"],
                JournalFile.part == values["part"],
            )
        )
    ).scalar_one()
    existing.ingest_job_id = ingest_job_id
    existing.uploaded_by = uploaded_by
    return existing


async def _finalise_file(
    session: AsyncSession, journal_file: JournalFile, result: FileResult
) -> None:
    """Write the per-file counters back onto `journal_file`."""
    journal_file.status = result.status
    journal_file.events_read = result.events_read
    journal_file.events_stored = result.events_stored
    journal_file.events_discarded = result.events_discarded
    journal_file.events_duplicate = result.events_duplicate
    journal_file.events_unknown = result.events_unknown
    journal_file.error = result.error

    if result.unknown_event_names:
        # Once per file, not once per event (03-ARCHITECTURE.md "Failure
        # modes": counted, logged once per event name per run, never fatal).
        logger.info(
            "ingest.unknown_events",
            extra=log_extra(
                filename=result.filename,
                names=result.unknown_event_names[:20],
                count=result.events_unknown,
            ),
        )
