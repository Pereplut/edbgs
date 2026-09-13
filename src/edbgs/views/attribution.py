"""View models for the attribution panel and conflict tracking.

Implements the rendering half of `FR-ATR-07/08` and `FR-BGS-02`, and it is
where CLAUDE.md domain rule 8 is enforced: `explained_score` is ordinal, so
nothing here formats it as a percentage or as a prediction. The only
percentage this module produces is `share_percent`, and that is a share of
an *observed* movement, labelled as an interpretation — which is what
03-ARCHITECTURE.md asks for: "show observed delta as fact, our recorded
actions as fact, and the explained/residual split as an interpretation,
labelled as such".

The distinction the templates rely on:

- `observed_delta_label` and every conflict score are **facts**.
- `score_label` is a **rank** — a bare number with no unit and no sign of
  being a quantity of influence.
- `residual_label` and `share_percent` are **interpretation**, and the panel
  carries the words that say so.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel

from edbgs.bgs.weights import MODEL_VERSION, claimed_share
from edbgs.models.bgs import Attribution, ConflictDay
from edbgs.models.enums import ActivityUnit, ConflictStatus


class ContributionRow(BaseModel):
    """One activity type's share of a cell's explained score."""

    activity_type: str
    count: int
    magnitude: float
    unit: str
    score: float

    @property
    def type_label(self) -> str:
        return self.activity_type.replace("_", " ")

    @property
    def magnitude_label(self) -> str:
        if self.unit == ActivityUnit.credits.value:
            return f"{self.magnitude:,.0f} cr"
        if self.unit == ActivityUnit.tonnes.value:
            return f"{self.magnitude:,.0f} t"
        return f"{self.magnitude:,.0f}"

    @property
    def score_label(self) -> str:
        """A rank, not a quantity. No unit, because it has none."""
        return f"{self.score:+,.1f}"


class AttributionRow(BaseModel):
    """One `(tick, system, faction)` cell, as the panel shows it (`FR-ATR-07`)."""

    system_address: int
    system_name: str | None
    faction_id: int
    faction_name: str
    observed_delta: float | None
    explained_score: float
    residual: float | None
    activity_count: int
    model_version: int
    is_divergent: bool
    divergence: float | None
    contributions: list[ContributionRow] = []

    @property
    def observed_delta_label(self) -> str:
        """Influence points, as a fact. `None` means no previous tick."""
        if self.observed_delta is None:
            return "—"
        return f"{self.observed_delta * 100:+.2f}"

    @property
    def score_label(self) -> str:
        return f"{self.explained_score:+,.1f}"

    @property
    def residual_label(self) -> str:
        if self.residual is None:
            return "—"
        return f"{self.residual * 100:+.2f}"

    @property
    def share_percent(self) -> int | None:
        """How much of the observed movement our records account for.

        A share of a fact, never a predicted influence value. `None` when
        there is no movement to take a share of.
        """
        if self.observed_delta is None or self.observed_delta == 0:
            return None
        return round(claimed_share(self.explained_score, self.observed_delta) * 100)

    @property
    def is_unaccounted(self) -> bool:
        """The whole movement is residual: nothing of ours explains it."""
        return self.activity_count == 0 and self.observed_delta not in (None, 0)

    @property
    def divergence_label(self) -> str:
        if self.divergence is None:
            return "—"
        return f"{self.divergence * 100:+.2f}"

    @property
    def moved(self) -> bool:
        return self.observed_delta is not None and self.observed_delta != 0

    @classmethod
    def from_row(
        cls,
        row: Attribution,
        *,
        faction_name: str,
        system_name: str | None,
    ) -> AttributionRow:
        breakdown: dict[str, Any] = row.breakdown or {}
        contributions = [
            ContributionRow(
                activity_type=activity_type,
                count=int(entry.get("count", 0)),
                magnitude=float(entry.get("magnitude", 0.0)),
                unit=str(entry.get("unit", ActivityUnit.occurrences.value)),
                score=float(entry.get("score", 0.0)),
            )
            for activity_type, entry in sorted(
                breakdown.items(),
                key=lambda item: abs(float(item[1].get("score", 0.0))),
                reverse=True,
            )
        ]
        return cls(
            system_address=row.system_address,
            system_name=system_name,
            faction_id=row.faction_id,
            faction_name=faction_name,
            observed_delta=(
                float(row.observed_delta) if row.observed_delta is not None else None
            ),
            explained_score=float(row.explained_score),
            residual=float(row.residual) if row.residual is not None else None,
            activity_count=row.activity_count,
            model_version=row.model_version,
            is_divergent=row.is_divergent,
            divergence=float(row.divergence) if row.divergence is not None else None,
            contributions=contributions,
        )


class AttributionPanel(BaseModel):
    """Every attributed cell of one tick, with the caveats attached.

    The caveat text is part of the view model rather than the template
    because `FR-ATR-08` is a rule about what the software may claim, and a
    rule that lives in a template is one edit away from being dropped.
    """

    rows: list[AttributionRow] = []
    model_version: int = MODEL_VERSION

    @property
    def is_empty(self) -> bool:
        return not self.rows

    @property
    def moved_rows(self) -> list[AttributionRow]:
        """Cells that actually moved, largest movement first."""
        return sorted(
            (row for row in self.rows if row.moved),
            key=lambda row: abs(row.observed_delta or 0.0),
            reverse=True,
        )

    @property
    def divergent_rows(self) -> list[AttributionRow]:
        return [row for row in self.rows if row.is_divergent]

    @property
    def caveat(self) -> str:
        """What the numbers are, in the words the rule requires."""
        return (
            "Observed movement is a fact. The score is an ordinal rank of "
            "recorded squadron activity — not a percentage and not a "
            "prediction. The split between explained and unaccounted is an "
            "interpretation."
        )


class ConflictDayRow(BaseModel):
    """One score line of a conflict."""

    tick_id: int
    score_a: int
    score_b: int
    status: str
    observed_at: datetime
    source: str

    @classmethod
    def from_row(cls, row: ConflictDay) -> ConflictDayRow:
        return cls(
            tick_id=row.tick_id,
            score_a=row.score_a,
            score_b=row.score_b,
            status=row.status.value,
            observed_at=row.observed_at,
            source=row.source.value,
        )


class ConflictView(BaseModel):
    """One war, civil war or election (`FR-BGS-02`)."""

    id: int
    system_address: int
    system_name: str | None
    type: str
    status: str
    faction_a_name: str
    faction_b_name: str
    score_a: int
    score_b: int
    winner_faction_name: str | None
    first_seen_at: datetime
    last_seen_at: datetime
    days: list[ConflictDayRow] = []

    @property
    def type_label(self) -> str:
        return {"civilwar": "civil war"}.get(self.type, self.type)

    @property
    def is_resolved(self) -> bool:
        return self.status == ConflictStatus.resolved.value

    @property
    def is_draw(self) -> bool:
        """Resolved with no winner. A real outcome, not missing data."""
        return self.is_resolved and self.winner_faction_name is None

    @property
    def score_label(self) -> str:
        return f"{self.score_a}–{self.score_b}"

    @property
    def leader_name(self) -> str | None:
        if self.score_a > self.score_b:
            return self.faction_a_name
        if self.score_b > self.score_a:
            return self.faction_b_name
        return None
