"""View models for the system, monitored-systems and faction pages.

Implements the rendering half of FR-UI-01/02/03/04/05/08 and `UC-05`/`06`/`07`.

Two rules from the spec are enforced here rather than in templates, because
a template is the wrong place to decide either:

- **`FR-UI-05`** — "Every data point shows its age and source; stale data
  (> 2 ticks) is visually marked." Age and source travel with every observed
  value, and `is_stale` is computed once.
- **`FR-UI-04`** — "Home faction is visually distinguished everywhere;
  opposition factions are framed relative to it." Which faction is home is a
  squadron setting, so the relation is resolved when the view model is built
  and the template only reads a label.

`FR-UI-08` outbound Inara links are built here too: `D-01` allows links out
and forbids fetching, and keeping the URL construction in one place makes
that boundary visible.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal
from urllib.parse import quote

from pydantic import BaseModel

from edbgs.bgs.presence import ResolvedPresence, SystemSummary
from edbgs.models.galaxy import Faction, StarSystem, Station

INARA_SYSTEM_URL = "https://inara.cz/elite/starsystem/?search="
INARA_FACTION_URL = "https://inara.cz/elite/minorfaction/?search="

# `FR-UI-05` marks data stale after two ticks. Ticks arrive in Phase 5, so
# until `tick` exists the threshold is a wall-clock stand-in for "about two
# BGS days". Phase 5 replaces the constant with a real tick count; the
# rendering does not change.
STALE_AFTER_SECONDS = 2 * 26 * 3600

FactionRelation = Literal["home", "ally", "hostile", "neutral"]


def inara_system_url(system_address: int) -> str:
    """`FR-UI-08`. Outbound only — Inara is never fetched from (`D-01`)."""
    return f"{INARA_SYSTEM_URL}{system_address}"


def inara_faction_url(name: str) -> str:
    return f"{INARA_FACTION_URL}{quote(name)}"


def _age_label(seconds: float | None) -> str:
    """Human age, coarse on purpose: nobody needs seconds on a two-day-old value."""
    if seconds is None:
        return "never"
    if seconds < 90:
        return "just now"
    if seconds < 3600:
        return f"{int(seconds // 60)} min ago"
    if seconds < 86400:
        return f"{int(seconds // 3600)} h ago"
    return f"{int(seconds // 86400)} d ago"


class PresenceView(BaseModel):
    """One row of a system's faction table (`FR-UI-01`)."""

    faction_id: int
    faction_name: str
    influence: float | None
    state: str | None
    active_states: list[str]
    pending_states: list[str]
    recovering_states: list[str]
    happiness: str | None
    is_controlling: bool
    relation: FactionRelation
    observed_at: datetime
    source: str
    age_seconds: float

    @property
    def influence_percent(self) -> str:
        """Influence is a fraction in the journal; percent is how players read it."""
        if self.influence is None:
            return "—"
        return f"{self.influence * 100:.1f}%"

    @property
    def age_label(self) -> str:
        return _age_label(self.age_seconds)

    @property
    def is_stale(self) -> bool:
        return self.age_seconds > STALE_AFTER_SECONDS

    @property
    def is_home(self) -> bool:
        return self.relation == "home"

    @property
    def happiness_label(self) -> str:
        """`$Faction_HappinessBand2;` is a symbol, not display text (`D-14`).

        Mapped here rather than matched on anywhere: the symbol stays the
        key, and this is the one place that turns it into words.
        """
        if not self.happiness:
            return "—"
        bands = {
            "$Faction_HappinessBand1;": "Elated",
            "$Faction_HappinessBand2;": "Happy",
            "$Faction_HappinessBand3;": "Discontented",
            "$Faction_HappinessBand4;": "Unhappy",
            "$Faction_HappinessBand5;": "Despondent",
        }
        return bands.get(self.happiness, self.happiness)

    @property
    def inara_url(self) -> str:
        return inara_faction_url(self.faction_name)

    @classmethod
    def from_resolved(
        cls, presence: ResolvedPresence, *, relation: FactionRelation
    ) -> PresenceView:
        return cls(
            faction_id=presence.faction_id,
            faction_name=presence.faction_name,
            influence=presence.influence,
            state=presence.state,
            active_states=presence.active_states,
            pending_states=presence.pending_states,
            recovering_states=presence.recovering_states,
            happiness=presence.happiness,
            is_controlling=presence.is_controlling,
            relation=relation,
            observed_at=presence.observed_at,
            source=presence.source,
            age_seconds=presence.age_seconds,
        )


class StationView(BaseModel):
    """One row of a system's station list (`FR-UI-01` step 5)."""

    market_id: int
    name: str
    station_type: str | None
    is_carrier: bool
    distance_ls: float | None
    pad_large: int | None
    updated_at: datetime

    @property
    def pads(self) -> str:
        return "L" if self.pad_large else "M/S"

    @classmethod
    def from_row(cls, station: Station) -> StationView:
        return cls(
            market_id=station.market_id,
            name=station.name,
            station_type=station.station_type,
            is_carrier=station.is_carrier,
            distance_ls=station.distance_ls,
            pad_large=station.pad_large,
            updated_at=station.updated_at,
        )


class SystemHeaderView(BaseModel):
    """The system page header (`FR-UI-01`)."""

    system_address: int
    name: str
    population: int | None
    allegiance: str | None
    government: str | None
    security: str | None
    economy_primary: str | None
    economy_secondary: str | None
    updated_at: datetime | None
    updated_source: str | None
    is_monitored: bool

    @property
    def inara_url(self) -> str:
        return inara_system_url(self.system_address)

    @property
    def age_label(self) -> str:
        if self.updated_at is None:
            return "never"
        return _age_label((datetime.now(UTC) - self.updated_at).total_seconds())

    @classmethod
    def from_row(cls, system: StarSystem, *, is_monitored: bool) -> SystemHeaderView:
        return cls(
            system_address=system.system_address,
            name=system.name,
            population=system.population,
            allegiance=system.allegiance,
            government=system.government,
            security=system.security,
            economy_primary=system.economy_primary,
            economy_secondary=system.economy_secondary,
            updated_at=system.updated_at,
            updated_source=system.updated_source.value if system.updated_source else None,
            is_monitored=is_monitored,
        )


class MonitoredSystemRow(BaseModel):
    """One row of the monitored systems table (`FR-UI-02`, `UC-06`)."""

    system_address: int
    name: str | None
    priority: int | None
    note: str | None
    home_influence: float | None
    home_state: str | None
    home_rank: int | None
    faction_count: int
    controlling_faction: str | None
    age_seconds: float | None
    observation_count: int

    @property
    def display_name(self) -> str:
        return self.name or f"System {self.system_address}"

    @property
    def home_influence_percent(self) -> str:
        if self.home_influence is None:
            return "—"
        return f"{self.home_influence * 100:.1f}%"

    @property
    def age_label(self) -> str:
        return _age_label(self.age_seconds)

    @property
    def is_stale(self) -> bool:
        return self.age_seconds is None or self.age_seconds > STALE_AFTER_SECONDS

    @property
    def has_data(self) -> bool:
        return self.observation_count > 0

    @classmethod
    def from_summary(cls, summary: SystemSummary) -> MonitoredSystemRow:
        return cls(
            system_address=summary.system_address,
            name=summary.name,
            priority=summary.priority,
            note=summary.note,
            home_influence=summary.home_faction_influence,
            home_state=summary.home_faction_state,
            home_rank=summary.home_faction_rank,
            faction_count=summary.faction_count,
            controlling_faction=summary.controlling_faction,
            age_seconds=summary.age_seconds,
            observation_count=summary.observation_count,
        )


class FactionSystemRow(BaseModel):
    """One row of the faction page (`FR-UI-03`, `UC-07`)."""

    system_address: int
    system_name: str | None
    influence: float | None
    rank: int | None
    state: str | None
    is_controlling: bool
    age_seconds: float
    source: str

    @property
    def display_name(self) -> str:
        return self.system_name or f"System {self.system_address}"

    @property
    def influence_percent(self) -> str:
        if self.influence is None:
            return "—"
        return f"{self.influence * 100:.1f}%"

    @property
    def age_label(self) -> str:
        return _age_label(self.age_seconds)

    @property
    def is_stale(self) -> bool:
        return self.age_seconds > STALE_AFTER_SECONDS


class FactionPageView(BaseModel):
    """The faction page: totals plus one row per monitored system."""

    faction_id: int
    name: str
    allegiance: str | None
    government: str | None
    is_player_faction: bool
    relation: FactionRelation
    systems: list[FactionSystemRow]

    @property
    def systems_present(self) -> int:
        return len(self.systems)

    @property
    def systems_controlled(self) -> int:
        return sum(1 for row in self.systems if row.is_controlling)

    @property
    def inara_url(self) -> str:
        return inara_faction_url(self.name)

    @classmethod
    def from_rows(
        cls,
        faction: Faction,
        rows: list[FactionSystemRow],
        *,
        relation: FactionRelation,
    ) -> FactionPageView:
        return cls(
            faction_id=faction.id,
            name=faction.name,
            allegiance=faction.allegiance,
            government=faction.government,
            is_player_faction=faction.is_player_faction,
            relation=relation,
            systems=rows,
        )


class SystemCandidateView(BaseModel):
    """One EDSM candidate on the add-a-system confirmation step (`UC-04` 2a)."""

    system_address: int
    name: str
    coordinates: str
    population: int | None
    allegiance: str | None
    controlling_faction: str | None
