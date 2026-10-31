"""View models for ticks and activity.

Implements the rendering half of FR-UI-09 (tick view) and the activity
section of FR-UI-01, and enforces FR-TEN-05/06 — per-CMDR activity is
visible only subject to `contribution_visibility` (`AS-08`).

Two spec rules are decided here rather than in a template:

- **`FR-ATR-08`**: the explained score is ordinal and directional and is
  *never* presented as a predicted influence percentage. Phase 6 computes
  it; this layer already refuses to format any such number as a percentage,
  so the rule is in place before the number exists.
- **`FR-TEN-06`**: `aggregate_only` means totals per activity type with no
  CMDR names, for anybody. The view model produces one shape or the other,
  so a template cannot leak a name by rendering the wrong field.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel

from edbgs.models.bgs import Activity, Tick
from edbgs.models.enums import ActivityUnit, TickSource


class TickView(BaseModel):
    """One tick, as the tick list and the system page show it."""

    id: int
    window_start: datetime
    window_end: datetime
    source: str
    confidence: float
    systems_agreeing: int
    note: str | None

    @property
    def is_provisional(self) -> bool:
        """Inference alone is provisional, "and every view built on it says so".

        03-ARCHITECTURE.md. A tick the community API has confirmed is not
        provisional; one we only inferred is, however many systems agreed on
        it, because the window is a bound rather than an instant. `OQ-02` is
        answered (`D-35`), so a list now routinely holds both and the label
        is the difference.
        """
        return self.source != TickSource.api_confirmed.value

    @property
    def window_label(self) -> str:
        """A tick is a window, not an instant, so it is shown as one."""
        if self.window_start.date() == self.window_end.date():
            return (
                f"{self.window_start:%Y-%m-%d %H:%M}–{self.window_end:%H:%M} UTC"
            )
        return f"{self.window_start:%Y-%m-%d %H:%M} – {self.window_end:%Y-%m-%d %H:%M} UTC"

    @property
    def width_hours(self) -> float:
        return (self.window_end - self.window_start).total_seconds() / 3600

    @classmethod
    def from_row(cls, tick: Tick) -> TickView:
        return cls(
            id=tick.id,
            window_start=tick.window_start,
            window_end=tick.window_end,
            source=tick.source.value,
            confidence=float(tick.confidence),
            systems_agreeing=tick.systems_agreeing,
            note=tick.note,
        )


class ActivityRow(BaseModel):
    """One recorded action, with the CMDR named."""

    activity_type: str
    magnitude: float
    unit: str
    occurred_at: datetime
    cmdr_name: str | None
    beneficiary: str | None
    harmed: str | None

    @property
    def magnitude_label(self) -> str:
        """Formatted by unit: credits and counts are not the same quantity."""
        if self.unit == ActivityUnit.credits.value:
            return f"{self.magnitude:,.0f} cr"
        if self.unit == ActivityUnit.tonnes.value:
            return f"{self.magnitude:,.0f} t"
        return f"{self.magnitude:,.0f}"

    @property
    def type_label(self) -> str:
        return self.activity_type.replace("_", " ")


class ActivityTotal(BaseModel):
    """Totals per activity type, with no CMDR named (`aggregate_only`)."""

    activity_type: str
    unit: str
    total: float
    count: int

    @property
    def type_label(self) -> str:
        return self.activity_type.replace("_", " ")

    @property
    def total_label(self) -> str:
        if self.unit == ActivityUnit.credits.value:
            return f"{self.total:,.0f} cr"
        return f"{self.total:,.0f}"


class ActivityPanel(BaseModel):
    """What a viewer may see of a squadron's activity in one system.

    Exactly one of `rows` and `totals` is populated, decided by the
    squadron's `contribution_visibility` and the viewer's rank. Producing
    both and letting the template choose would put the tenancy rule in the
    template, which is the bug class CLAUDE.md names.
    """

    visibility: str
    can_see_cmdrs: bool
    rows: list[ActivityRow] = []
    totals: list[ActivityTotal] = []

    @property
    def is_empty(self) -> bool:
        return not self.rows and not self.totals

    @property
    def explanation(self) -> str:
        """Why the panel shows what it shows, in words a pilot can act on."""
        if self.can_see_cmdrs:
            return "Showing individual actions, per your squadron's visibility setting."
        if self.visibility == "aggregate_only":
            return (
                "This squadron shows totals only — no commander names, for "
                "anyone. Change it in squadron settings."
            )
        return (
            "Totals only: individual contributions are visible to officers "
            "and above in this squadron."
        )


def to_row(
    activity: Activity,
    *,
    cmdr_name: str | None,
    beneficiary: str | None,
    harmed: str | None,
) -> ActivityRow:
    return ActivityRow(
        activity_type=activity.activity_type.value,
        magnitude=float(activity.magnitude),
        unit=activity.unit.value,
        occurred_at=activity.occurred_at,
        cmdr_name=cmdr_name,
        beneficiary=beneficiary,
        harmed=harmed,
    )


class TickPresenceRow(BaseModel):
    """One `(faction)` cell of a tick, with its delta (`FR-BGS-01`)."""

    faction_id: int
    faction_name: str
    influence: float | None
    influence_delta: float | None
    state: str | None
    is_controlling: bool
    is_disputed: bool
    resolved_source: str | None

    @property
    def influence_percent(self) -> str:
        if self.influence is None:
            return "—"
        return f"{self.influence * 100:.1f}%"

    @property
    def delta_label(self) -> str:
        """A delta of `None` is "no previous tick", which is not "no change"."""
        if self.influence_delta is None:
            return "—"
        return f"{self.influence_delta * 100:+.2f}"

    @property
    def moved_up(self) -> bool:
        return self.influence_delta is not None and self.influence_delta > 0

    @property
    def moved_down(self) -> bool:
        return self.influence_delta is not None and self.influence_delta < 0
