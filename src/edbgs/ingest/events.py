"""Pydantic models for the journal events the pipeline understands.

Implements the parsing half of FR-ING-13 (an unknown event is counted, never
fatal) and FR-ING-17 / D-14 (match and key on symbols and numeric ids; a
`*_Localised` string is display text and is never used as a key).

Every model is `extra="allow"`: journals gain fields between game versions,
and a parser that rejects an event because Frontier added a key is a parser
that breaks on patch day. `JournalEvent` is the permissive base every unknown
event falls through to (03-ARCHITECTURE.md, "unknown events fall through to a
permissive base").

Only the fields the pipeline actually reads are declared. The full payload is
retained separately in `raw_event.payload` after stripping, so Phase 5 can
derive activity from fields nothing models yet.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


class JournalEvent(BaseModel):
    """Any journal line. The permissive base for unknown events."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    event: str
    timestamp: datetime

    @field_validator("timestamp")
    @classmethod
    def _require_utc(cls, value: datetime) -> datetime:
        """Journals stamp UTC with a trailing `Z`; make that explicit.

        A naive datetime reaching the database is a test failure
        (`NFR-QUAL-03`, CLAUDE.md domain rule 2), so it is rejected here
        rather than at the boundary it would otherwise slip past.
        """
        if value.tzinfo is None:
            raise ValueError("journal timestamps must be timezone-aware")
        return value


class Fileheader(BaseModel):
    """First line of every journal file. Carries the galaxy gate's inputs."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    timestamp: datetime
    part: int = Field(default=1, alias="part")
    gameversion: str = ""
    build: str = ""
    language: str = ""
    odyssey: bool = False


class FactionPresence(BaseModel):
    """One entry of `Factions[]` on a position event.

    The influence/state/happiness payload this project exists to record.
    """

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    name: str = Field(alias="Name")
    influence: float | None = Field(default=None, alias="Influence")
    faction_state: str | None = Field(default=None, alias="FactionState")
    government: str | None = Field(default=None, alias="Government")
    allegiance: str | None = Field(default=None, alias="Allegiance")
    happiness: str | None = Field(default=None, alias="Happiness")
    active_states: list[dict[str, Any]] = Field(default_factory=list, alias="ActiveStates")
    pending_states: list[dict[str, Any]] = Field(default_factory=list, alias="PendingStates")
    recovering_states: list[dict[str, Any]] = Field(
        default_factory=list, alias="RecoveringStates"
    )

    @staticmethod
    def state_names(states: list[dict[str, Any]]) -> list[str]:
        """Pull `State` symbols out of an `ActiveStates`-shaped list.

        The game reports `[{"State": "Boom"}, ...]`; `Trend` also appears on
        pending and recovering entries. Only the symbol is a key.
        """
        names: list[str] = []
        for entry in states:
            symbol = entry.get("State")
            if isinstance(symbol, str) and symbol:
                names.append(symbol)
        return names


class ConflictFaction(BaseModel):
    """One side of a `Conflicts[]` entry.

    `Stake` is a station *name* and may be empty (505 of 1,866 sides in the
    corpus). It is resolved to a `MarketID` later, where the station table
    can be consulted; keeping the name here would make it a key, which it
    is not (CLAUDE.md domain rule 1).
    """

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    name: str = Field(default="", alias="Name")
    stake: str = Field(default="", alias="Stake")
    won_days: int = Field(default=0, alias="WonDays")


class ConflictEntry(BaseModel):
    """One entry of `Conflicts[]` on a position event (`FR-BGS-02`).

    Present on `FSDJump`, `Location` and `CarrierJump` — 933 entries across
    277 files of the corpus. This is the whole of what the game tells us
    about a conflict: the two sides, their stakes, their won-day scores and
    a status symbol. It is a far better source than inferring a conflict
    from two factions happening to share a `War` state in the same system,
    because it says *who is fighting whom* rather than leaving it to be
    guessed from a pair of independent state lists.
    """

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    war_type: str = Field(default="", alias="WarType")
    status: str = Field(default="", alias="Status")
    faction_1: ConflictFaction = Field(default_factory=ConflictFaction, alias="Faction1")
    faction_2: ConflictFaction = Field(default_factory=ConflictFaction, alias="Faction2")

    @property
    def is_complete(self) -> bool:
        """Both sides named and a recognised war type — otherwise unusable."""
        return bool(self.faction_1.name and self.faction_2.name and self.war_type)


class StationFaction(BaseModel):
    """`StationFaction` on `Docked` / `Location`.

    `{"Name": "FleetCarrier"}` is a synthetic marker, not a minor faction,
    and must never be inserted into `faction` (CLAUDE.md domain rule 3).
    """

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    name: str = Field(default="", alias="Name")
    faction_state: str | None = Field(default=None, alias="FactionState")


class PositionEvent(JournalEvent):
    """`Location`, `FSDJump`, `CarrierJump`, `Docked`, `SupercruiseExit`, ...

    One model rather than six: the fields the pipeline reads are the same in
    each, and the differences that matter (whether `Factions[]` is present,
    whether a station is involved) are answered by whether the field is
    populated, not by which class it is.
    """

    star_system: str | None = Field(default=None, alias="StarSystem")
    system_address: int | None = Field(default=None, alias="SystemAddress")
    star_pos: list[float] | None = Field(default=None, alias="StarPos")
    population: int | None = Field(default=None, alias="Population")
    system_allegiance: str | None = Field(default=None, alias="SystemAllegiance")
    system_government: str | None = Field(default=None, alias="SystemGovernment")
    system_security: str | None = Field(default=None, alias="SystemSecurity")
    system_economy: str | None = Field(default=None, alias="SystemEconomy")
    system_second_economy: str | None = Field(default=None, alias="SystemSecondEconomy")
    system_faction: dict[str, Any] | None = Field(default=None, alias="SystemFaction")
    factions: list[FactionPresence] = Field(default_factory=list, alias="Factions")
    conflicts: list[ConflictEntry] = Field(default_factory=list, alias="Conflicts")

    market_id: int | None = Field(default=None, alias="MarketID")
    station_name: str | None = Field(default=None, alias="StationName")
    station_type: str | None = Field(default=None, alias="StationType")
    station_faction: StationFaction | None = Field(default=None, alias="StationFaction")
    station_services: list[str] | None = Field(default=None, alias="StationServices")
    station_economies: list[dict[str, Any]] | None = Field(
        default=None, alias="StationEconomies"
    )
    landing_pads: dict[str, Any] | None = Field(default=None, alias="LandingPads")
    distance_from_star_ls: float | None = Field(default=None, alias="DistFromStarLS")

    @property
    def controlling_faction_name(self) -> str | None:
        """`SystemFaction.Name`, when the event names a controlling faction."""
        if not self.system_faction:
            return None
        name = self.system_faction.get("Name")
        return name if isinstance(name, str) and name else None


class CommanderEvent(JournalEvent):
    """`Commander` and `LoadGame` — the FID/name binding (`FR-AUTH-05`).

    Credits, ship and loan are stripped from the payload before storage; this
    model simply never looks at them.
    """

    fid: str | None = Field(default=None, alias="FID")
    name: str | None = Field(default=None, alias="Name")


def parse_event(payload: dict[str, Any]) -> JournalEvent:
    """Parse one journal line into the most specific model that fits.

    Never raises for an unrecognised `event` name: that is `FR-ING-13`, and
    the caller counts it. A line that is not a usable event at all — no
    `event`, no `timestamp`, a naive timestamp — raises `ValueError`, and the
    caller counts that separately as a malformed line (`FR-ING-13`, "line
    skipped and counted; file continues").
    """
    name = payload.get("event")
    if not isinstance(name, str):
        raise ValueError("journal line has no 'event' field")

    from edbgs.ingest.whitelist import POSITION_EVENTS

    if name in POSITION_EVENTS:
        return PositionEvent.model_validate(payload)
    if name in {"Commander", "LoadGame"}:
        return CommanderEvent.model_validate(payload)
    return JournalEvent.model_validate(payload)
