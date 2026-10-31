"""Published shapes for the BGS half of `/api/v1`.

Implements FR-API-01 over 05-API.md's read table: monitored systems, one
system, its tick-bucketed influence series, its activity, factions, ticks
and attribution.

These are separate models from `edbgs.views.*` on purpose. A view model
exists to make one page render and may be reshaped whenever that page
changes; this is a **published contract** that generated clients are built
against (`FR-API-04`). Sharing one class between the two would make a
template tweak a breaking API change.

Three domain rules are carried in the field documentation rather than left
for a client to infer, because every one of them has a wrong reading that
looks plausible:

- **Influence is a fraction, not a percentage** (0.0–1.0), exactly as the
  journal writes it. A client that multiplies by 100 is doing presentation;
  one that assumes the API already did is off by two orders of magnitude.
- **`explained_score` is ordinal and unitless** and is never a predicted
  influence movement (`FR-ATR-08`, domain rule 8). `observed_delta` and
  `residual` are the only influence-unit quantities on an attribution row.
- **A tick is a window, not an instant.** `source` says which signal
  produced it and `confidence` how much to trust it, and both travel with
  every tick rather than being assumed: an `inferred` window is a bound our
  own observations support, an `api_confirmed` one agrees with the community
  tick detector (`D-35`).
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from edbgs.bgs.presence import ResolvedPresence, SystemSummary
from edbgs.models.bgs import Attribution, Tick
from edbgs.models.galaxy import Faction, StarSystem, Station
from edbgs.schemas.api import Observed, age_of
from edbgs.views.activity import ActivityPanel
from edbgs.views.attribution import AttributionPanel, ConflictView

INFLUENCE_NOTE = "Fraction of the system's influence, 0.0–1.0, as the journal writes it."


class MonitoredSystemOut(BaseModel):
    """One row of `GET /systems` (`FR-UI-02`'s data, as JSON)."""

    model_config = ConfigDict(frozen=True)

    system_address: int = Field(description="The key. Names are display only.")
    name: str | None
    priority: int | None
    note: str | None
    home_faction_influence: float | None = Field(default=None, description=INFLUENCE_NOTE)
    home_faction_state: str | None
    home_faction_rank: int | None = Field(
        default=None, description="1 is the highest-influence faction in the system."
    )
    faction_count: int
    controlling_faction: str | None
    observation_count: int
    age_seconds: float | None = Field(
        default=None, description="Age of the newest observation in this system."
    )

    @classmethod
    def from_summary(cls, summary: SystemSummary) -> MonitoredSystemOut:
        return cls(
            system_address=summary.system_address,
            name=summary.name,
            priority=summary.priority,
            note=summary.note,
            home_faction_influence=summary.home_faction_influence,
            home_faction_state=summary.home_faction_state,
            home_faction_rank=summary.home_faction_rank,
            faction_count=summary.faction_count,
            controlling_faction=summary.controlling_faction,
            observation_count=summary.observation_count,
            age_seconds=summary.age_seconds,
        )


class PresenceOut(Observed):
    """One faction's current presence in one system."""

    model_config = ConfigDict(frozen=True)

    faction_id: int
    faction_name: str
    influence: float | None = Field(default=None, description=INFLUENCE_NOTE)
    state: str | None
    active_states: list[str]
    pending_states: list[str]
    recovering_states: list[str]
    happiness: str | None
    is_controlling: bool

    @classmethod
    def from_resolved(cls, row: ResolvedPresence) -> PresenceOut:
        return cls(
            faction_id=row.faction_id,
            faction_name=row.faction_name,
            influence=row.influence,
            state=row.state,
            active_states=row.active_states,
            pending_states=row.pending_states,
            recovering_states=row.recovering_states,
            happiness=row.happiness,
            is_controlling=row.is_controlling,
            observed_at=row.observed_at,
            source=row.source,
            age_seconds=row.age_seconds,
        )


class StationOut(BaseModel):
    """One station in a system."""

    model_config = ConfigDict(frozen=True)

    market_id: int = Field(description="The key (`MarketID`). Names are display only.")
    name: str
    station_type: str | None
    is_carrier: bool = Field(
        description=(
            "Fleet carriers are excluded from default views and from every "
            "BGS calculation (`FR-MKT-03`)."
        )
    )
    distance_ls: float | None
    pad_large: int | None

    @classmethod
    def from_row(cls, station: Station) -> StationOut:
        return cls(
            market_id=station.market_id,
            name=station.name,
            station_type=station.station_type,
            is_carrier=station.is_carrier,
            distance_ls=station.distance_ls,
            pad_large=station.pad_large,
        )


class ConflictSideOut(BaseModel):
    """One side of a conflict, with the days it has won."""

    model_config = ConfigDict(frozen=True)

    faction_name: str
    score: int


class ConflictOut(BaseModel):
    """A war, civil war or election (`FR-BGS-02`, `D-30`).

    Read from the journal's own `Conflicts[]` array, which is the only
    source that says which two factions are at war *with each other*.
    """

    model_config = ConfigDict(frozen=True)

    id: int
    system_address: int
    system_name: str | None
    type: str = Field(description="war, civil_war or election.")
    status: str = Field(
        description=(
            "pending, active or resolved. `resolved` is ours: the game "
            "writes an empty status when a conflict is over (`D-30`)."
        )
    )
    sides: list[ConflictSideOut]
    winner_faction_name: str | None
    first_seen_at: datetime
    last_seen_at: datetime

    @classmethod
    def from_view(cls, view: ConflictView) -> ConflictOut:
        return cls(
            id=view.id,
            system_address=view.system_address,
            system_name=view.system_name,
            type=view.type,
            status=view.status,
            sides=[
                ConflictSideOut(faction_name=view.faction_a_name, score=view.score_a),
                ConflictSideOut(faction_name=view.faction_b_name, score=view.score_b),
            ],
            winner_faction_name=view.winner_faction_name,
            first_seen_at=view.first_seen_at,
            last_seen_at=view.last_seen_at,
        )


class SystemHeaderOut(BaseModel):
    """The static-ish facts about a system."""

    model_config = ConfigDict(frozen=True)

    system_address: int
    name: str
    population: int | None
    allegiance: str | None
    government: str | None
    security: str | None
    economy_primary: str | None
    economy_secondary: str | None
    is_monitored: bool = Field(
        description=(
            "False for a system this squadron has removed from monitoring: "
            "still readable, no longer ingested (`OQ-03`, `FR-MON-03`)."
        )
    )
    observed_at: datetime | None = None
    source: str | None = None
    age_seconds: float | None = None

    @classmethod
    def from_row(cls, system: StarSystem, *, is_monitored: bool) -> SystemHeaderOut:
        return cls(
            system_address=system.system_address,
            name=system.name,
            population=system.population,
            allegiance=system.allegiance,
            government=system.government,
            security=system.security,
            economy_primary=system.economy_primary,
            economy_secondary=system.economy_secondary,
            is_monitored=is_monitored,
            observed_at=system.updated_at,
            source=system.updated_source.value if system.updated_source else None,
            age_seconds=age_of(system.updated_at),
        )


class SystemDetailOut(BaseModel):
    """`GET /systems/{system_address}`: "header, current presences, stations, conflicts"."""

    model_config = ConfigDict(frozen=True)

    system: SystemHeaderOut
    presences: list[PresenceOut]
    stations: list[StationOut]
    conflicts: list[ConflictOut]


class InfluencePointOut(BaseModel):
    """One faction's influence in one tick (`GET /systems/{addr}/influence`)."""

    model_config = ConfigDict(frozen=True)

    tick_id: int
    window_start: datetime
    window_end: datetime
    faction_id: int
    faction_name: str
    influence: float | None = Field(default=None, description=INFLUENCE_NOTE)
    influence_delta: float | None = Field(
        default=None,
        description=(
            "Change against the previous tick's value for the same cell, in "
            "influence units. Null when there is no previous tick to compare "
            "with — which is not the same as zero."
        ),
    )
    state: str | None
    is_controlling: bool
    resolved_source: str | None = Field(
        default=None, description="Which source won this cell (`D-02`)."
    )


class FactionPresenceOut(BaseModel):
    """One system a faction is present in (`GET /factions/{faction_id}`)."""

    model_config = ConfigDict(frozen=True)

    system_address: int
    system_name: str | None
    influence: float | None = Field(default=None, description=INFLUENCE_NOTE)
    rank: int | None = Field(
        default=None, description="This faction's influence rank in that system."
    )
    state: str | None
    is_controlling: bool
    observed_at: datetime
    source: str
    age_seconds: float


class FactionDetailOut(BaseModel):
    """A faction across the squadron's monitored systems (`FR-UI-03`)."""

    model_config = ConfigDict(frozen=True)

    faction_id: int
    name: str
    government: str | None
    allegiance: str | None
    is_player_faction: bool
    systems: list[FactionPresenceOut]


class FactionSummaryOut(BaseModel):
    """One row of `GET /factions?search=` — a name search within our own data."""

    model_config = ConfigDict(frozen=True)

    faction_id: int
    name: str
    government: str | None
    allegiance: str | None
    is_player_faction: bool

    @classmethod
    def from_row(cls, faction: Faction) -> FactionSummaryOut:
        return cls(
            faction_id=faction.id,
            name=faction.name,
            government=faction.government,
            allegiance=faction.allegiance,
            is_player_faction=faction.is_player_faction,
        )


class TickOut(BaseModel):
    """One detected tick. A window, not an instant."""

    model_config = ConfigDict(frozen=True)

    id: int
    window_start: datetime
    window_end: datetime
    detected_at: datetime
    source: str = Field(
        description=(
            "`inferred` (detected from influence moving in several "
            "independent monitored systems) or `api_confirmed` (agreed with "
            "the community tick detector). A tick with `systems_agreeing` "
            "of 0 came from the API alone, for a period with no observations "
            "either side of it."
        )
    )
    confidence: float = Field(description="0.0–1.0. Inference alone is provisional.")
    is_provisional: bool = Field(
        description="True unless a tick API confirmed this window."
    )
    systems_agreeing: int = Field(
        description="How many independent systems moved together to produce it."
    )
    note: str | None

    @classmethod
    def from_row(cls, tick: Tick) -> TickOut:
        return cls(
            id=tick.id,
            window_start=tick.window_start,
            window_end=tick.window_end,
            detected_at=tick.detected_at,
            source=tick.source.value,
            confidence=float(tick.confidence),
            is_provisional=tick.source.value != "api_confirmed",
            systems_agreeing=tick.systems_agreeing,
            note=tick.note,
        )


class ContributionOut(BaseModel):
    """One activity type's share of an attribution row's ordinal score."""

    model_config = ConfigDict(frozen=True)

    activity_type: str
    count: int
    magnitude: float
    unit: str
    score: float = Field(description="Ordinal and unitless. Never an influence value.")


class AttributionOut(BaseModel):
    """One `(tick, system, faction)` cell (`FR-ATR-07`).

    `observed_delta` and `residual` are in influence units; `explained_score`
    is ordinal. `D-29` records how the second becomes a share of the first —
    the score is never converted *into* influence.
    """

    model_config = ConfigDict(frozen=True)

    system_address: int
    system_name: str | None
    faction_id: int
    faction_name: str
    observed_delta: float | None = Field(
        default=None, description="Fact, in influence units, from `presence_tick`."
    )
    explained_score: float = Field(
        description=(
            "Ordinal, unitless weighted sum of our pilots' recorded actions. "
            "Never a percentage and never a predicted influence movement "
            "(`FR-ATR-08`)."
        )
    )
    residual: float | None = Field(
        default=None,
        description=(
            "The part of the observed movement our records do not account "
            "for, in influence units. An interpretation, not a measurement."
        ),
    )
    activity_count: int
    model_version: int = Field(
        description="The (weights, scales, k) triple that produced this row."
    )
    is_divergent: bool = Field(
        description=(
            "True where journal and EDDN disagree beyond tolerance and the "
            "cell is flagged for officer review (`FR-ATR-10`)."
        )
    )
    divergence: float | None
    contributions: list[ContributionOut]

    @classmethod
    def from_panel(cls, panel: AttributionPanel) -> list[AttributionOut]:
        return [
            cls(
                system_address=row.system_address,
                system_name=row.system_name,
                faction_id=row.faction_id,
                faction_name=row.faction_name,
                observed_delta=row.observed_delta,
                explained_score=row.explained_score,
                residual=row.residual,
                activity_count=row.activity_count,
                model_version=row.model_version,
                is_divergent=row.is_divergent,
                divergence=row.divergence,
                contributions=[
                    ContributionOut(
                        activity_type=item.activity_type,
                        count=item.count,
                        magnitude=item.magnitude,
                        unit=item.unit,
                        score=item.score,
                    )
                    for item in row.contributions
                ],
            )
            for row in panel.rows
        ]

    @classmethod
    def from_row(
        cls, row: Attribution, *, system_name: str | None, faction_name: str
    ) -> AttributionOut:
        return cls(
            system_address=row.system_address,
            system_name=system_name,
            faction_id=row.faction_id,
            faction_name=faction_name,
            observed_delta=row.observed_delta,
            explained_score=row.explained_score,
            residual=row.residual,
            activity_count=row.activity_count,
            model_version=row.model_version,
            is_divergent=row.is_divergent,
            divergence=row.divergence,
            contributions=[],
        )


class ActivityRowOut(BaseModel):
    """One recorded action, with the commander named."""

    model_config = ConfigDict(frozen=True)

    activity_type: str
    magnitude: float
    unit: str
    occurred_at: datetime
    cmdr_name: str | None
    beneficiary: str | None
    harmed: str | None


class ActivityTotalOut(BaseModel):
    """Totals per activity type, with no commander named."""

    model_config = ConfigDict(frozen=True)

    activity_type: str
    unit: str
    total: float
    count: int


class ActivityOut(BaseModel):
    """`GET /systems/{addr}/activity` — visibility-filtered (`FR-TEN-05/06`).

    Exactly one of `rows` and `totals` is populated, decided by the
    squadron's `contribution_visibility` and the caller's rank. A client
    must handle both: a pilot in an `officers`-visibility squadron gets
    totals where an officer gets rows, and the shape is the answer, not an
    error.
    """

    model_config = ConfigDict(frozen=True)

    visibility: str = Field(description="aggregate_only, officers or members.")
    includes_cmdr_names: bool
    rows: list[ActivityRowOut]
    totals: list[ActivityTotalOut]

    @classmethod
    def from_panel(cls, panel: ActivityPanel) -> ActivityOut:
        return cls(
            visibility=panel.visibility,
            includes_cmdr_names=panel.can_see_cmdrs,
            rows=[
                ActivityRowOut(
                    activity_type=row.activity_type,
                    magnitude=row.magnitude,
                    unit=row.unit,
                    occurred_at=row.occurred_at,
                    cmdr_name=row.cmdr_name,
                    beneficiary=row.beneficiary,
                    harmed=row.harmed,
                )
                for row in panel.rows
            ],
            totals=[
                ActivityTotalOut(
                    activity_type=total.activity_type,
                    unit=total.unit,
                    total=total.total,
                    count=total.count,
                )
                for total in panel.totals
            ],
        )


__all__ = [
    "ActivityOut",
    "AttributionOut",
    "ConflictOut",
    "FactionDetailOut",
    "FactionPresenceOut",
    "FactionSummaryOut",
    "InfluencePointOut",
    "MonitoredSystemOut",
    "PresenceOut",
    "StationOut",
    "SystemDetailOut",
    "SystemHeaderOut",
    "TickOut",
]
