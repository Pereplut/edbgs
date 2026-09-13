"""Reading influence change out of `MissionCompleted.FactionEffects[]`.

`mission_effect` itself is a Phase 5 table. This module is here early
because the *rule* for reading these fields was settled from real data and
is easy to get subtly wrong — and getting it wrong loses influence changes
silently, which is the worst failure mode this project has.

Two things the game does that the obvious implementation gets wrong:

**1. The trend that signs the influence lives in `Influence[]`, not in
`Effects[]`.** They are two different axes and they disagree. Across the
corpus, `Effects[].Trend` takes all four values (`UpGood` 3001, `DownBad`
76, `DownGood` 46, `UpBad` 10) while `Influence[].Trend` takes only
`UpGood` (3182) and `DownBad` (52) — and the two containers disagree in 60
entries. Worse, a `FactionEffects[]` entry can carry `Influence[]` with **no
`Effects[]` at all**, so an implementation that signs the influence from
`Effects[].Trend` finds nothing and drops the change entirely:

    MISSION_Salvage_Illegal_name, DestinationSystem: Ngalinn
      Aitvas Corp.
        Effects  : EP_up, Trend=UpGood
        Influence: 3107509342922 (Mainani), Trend=UpGood,  '++'  -> +2
      HIP 11241 Patrons of Law
        (no Effects at all)
        Influence: 2557753529034 (Ngalinn),  Trend=DownBad, '+'   -> -1

**2. The influenced system is named per entry and is not the mission's
destination, the giver's system, or where the hand-in happened.** In the
example above the black boxes were delivered to Ngalinn, the giver was
Aitvas Corp., and the two influence changes land in *different* systems —
one of them not the destination. Each `Influence[]` entry carries its own
`SystemAddress`, and that is the only correct source (`D-03`: address, never
name; the name comes from `star_system` for display).

Magnitude is the length of the plus-run: `+` is 1, `++` is 2, up to `+++++`
seen in the corpus. Direction comes from the `Up`/`Down` half of the trend,
not from the `Good`/`Bad` half — `DownGood` is still a fall in influence.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final

logger = logging.getLogger(__name__)


class TrendDirection(StrEnum):
    """Which way a value moved."""

    up = "up"
    down = "down"


class TrendValence(StrEnum):
    """Whether the move was good or bad for the faction it applies to.

    Kept separate from direction because they are independent: `DownGood`
    is a fall in influence that is good news for somebody. Collapsing the
    two into one enum — as `04-DATA-MODEL.md` originally specified with
    `enum(up, down)` — loses exactly the distinction attribution needs.
    """

    good = "good"
    bad = "bad"


TRENDS: Final[dict[str, tuple[TrendDirection, TrendValence]]] = {
    "UpGood": (TrendDirection.up, TrendValence.good),
    "UpBad": (TrendDirection.up, TrendValence.bad),
    "DownGood": (TrendDirection.down, TrendValence.good),
    "DownBad": (TrendDirection.down, TrendValence.bad),
}
"""Every `Trend` value the game emits. Unknown values are not guessed at."""


@dataclass(frozen=True, slots=True)
class InfluenceChange:
    """One faction's influence change in one system, as a signed integer."""

    system_address: int
    delta: int
    trend: str
    direction: TrendDirection
    valence: TrendValence

    @property
    def marker(self) -> str:
        """The original plus-run, for display alongside the number."""
        return "+" * abs(self.delta)


def parse_trend(value: str | None) -> tuple[TrendDirection, TrendValence] | None:
    """Split a `Trend` into direction and valence, or None if unrecognised."""
    if not value:
        return None
    return TRENDS.get(value)


def marker_magnitude(marker: str | None) -> int:
    """The number of plus signs: `'+++'` is 3.

    Only `+` runs appear in the corpus — direction lives in the trend, never
    in the marker — but a `-` run is counted the same way rather than read as
    zero, so a future negative marker would be a magnitude rather than a
    silent nothing.
    """
    if not marker:
        return 0
    return sum(1 for character in marker if character in "+-")


def influence_delta(marker: str | None, trend: str | None) -> int | None:
    """Signed influence change: `('++', 'UpGood')` is `+2`, `('+', 'DownBad')` is `-1`.

    Returns None when the trend is unrecognised — a change of unknown
    direction is not the same as no change, and recording it as `0` would
    quietly average it into attribution.
    """
    parsed = parse_trend(trend)
    if parsed is None:
        if trend:
            logger.warning("influence.unknown_trend", extra={"trend": trend})
        return None

    direction, _valence = parsed
    magnitude = marker_magnitude(marker)
    return magnitude if direction is TrendDirection.up else -magnitude


def influence_changes(faction_effect: dict[str, Any]) -> list[InfluenceChange]:
    """Read every influence change out of one `FactionEffects[]` entry.

    Takes its trend from each `Influence[]` entry — never from `Effects[]`,
    which describes a different thing and can be absent entirely — and its
    system from that entry's own `SystemAddress`.
    """
    changes: list[InfluenceChange] = []
    for entry in faction_effect.get("Influence") or []:
        if not isinstance(entry, dict):
            continue
        system_address = entry.get("SystemAddress")
        if not isinstance(system_address, int):
            continue

        trend = entry.get("Trend")
        delta = influence_delta(entry.get("Influence"), trend)
        parsed = parse_trend(trend)
        if delta is None or parsed is None:
            continue

        direction, valence = parsed
        changes.append(
            InfluenceChange(
                system_address=system_address,
                delta=delta,
                trend=str(trend),
                direction=direction,
                valence=valence,
            )
        )
    return changes
