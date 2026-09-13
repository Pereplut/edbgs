"""Reading influence change out of `FactionEffects[]`.

Covers the rule settled in `D-22`: the sign comes from `Influence[].Trend`,
the magnitude from the plus-run, and the system from each entry's own
`SystemAddress`.

The corpus sweep at the end is the point of the file. It asserts that every
`(marker, trend)` pair in 713 real journals converts — so a `Trend` value
Frontier adds later shows up as a failing test rather than as influence
changes quietly dropped.
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

import pytest

from edbgs.ingest.influence import (
    TrendDirection,
    TrendValence,
    influence_changes,
    influence_delta,
    marker_magnitude,
    parse_trend,
)

JOURNALS = Path(__file__).resolve().parent / "fixtures" / "journals"

# The event this rule was derived from: an illegal black box salvage
# delivered to Ngalinn (04-DATA-MODEL.md "Notes from the sample data").
BLACK_BOX_SALVAGE = {
    "event": "MissionCompleted",
    "Name": "MISSION_Salvage_Illegal_name",
    "DestinationSystem": "Ngalinn",
    "Faction": "Aitvas Corp.",
    "FactionEffects": [
        {
            "Faction": "Aitvas Corp.",
            "Effects": [
                {"Effect": "$MISSIONUTIL_Interaction_Summary_EP_up;", "Trend": "UpGood"}
            ],
            "Influence": [
                {"SystemAddress": 3107509342922, "Trend": "UpGood", "Influence": "++"}
            ],
        },
        {
            # No `Effects` at all — the case that breaks any implementation
            # signing the influence from `Effects[].Trend`.
            "Faction": "HIP 11241 Patrons of Law",
            "Influence": [
                {"SystemAddress": 2557753529034, "Trend": "DownBad", "Influence": "+"}
            ],
        },
    ],
}


class TestMarkerMagnitude:
    @pytest.mark.parametrize(
        ("marker", "expected"),
        [("+", 1), ("++", 2), ("+++", 3), ("++++", 4), ("+++++", 5), ("", 0), (None, 0)],
    )
    def test_magnitude_is_the_length_of_the_run(
        self, marker: str | None, expected: int
    ) -> None:
        assert marker_magnitude(marker) == expected


class TestTrend:
    @pytest.mark.parametrize(
        ("trend", "direction", "valence"),
        [
            ("UpGood", TrendDirection.up, TrendValence.good),
            ("UpBad", TrendDirection.up, TrendValence.bad),
            ("DownGood", TrendDirection.down, TrendValence.good),
            ("DownBad", TrendDirection.down, TrendValence.bad),
        ],
    )
    def test_all_four_values_split_into_two_axes(
        self, trend: str, direction: TrendDirection, valence: TrendValence
    ) -> None:
        assert parse_trend(trend) == (direction, valence)

    def test_direction_signs_the_delta_not_valence(self) -> None:
        """`DownGood` is still a fall in influence."""
        assert influence_delta("++", "DownGood") == -2
        assert influence_delta("++", "UpBad") == +2

    def test_an_unrecognised_trend_is_none_not_zero(self) -> None:
        """A change of unknown direction is not the same as no change."""
        assert influence_delta("++", "Sideways") is None
        assert influence_delta("++", None) is None


class TestTheWorkedExample:
    """The event the rule was derived from, asserted end to end."""

    def test_both_factions_convert_as_specified(self) -> None:
        effects = BLACK_BOX_SALVAGE["FactionEffects"]
        assert isinstance(effects, list)

        aitvas = influence_changes(effects[0])
        assert len(aitvas) == 1
        assert aitvas[0].system_address == 3107509342922
        assert aitvas[0].delta == +2
        assert aitvas[0].marker == "++"

        patrons = influence_changes(effects[1])
        assert len(patrons) == 1
        assert patrons[0].system_address == 2557753529034
        assert patrons[0].delta == -1
        assert patrons[0].direction is TrendDirection.down

    def test_the_influenced_system_is_not_the_destination(self) -> None:
        """The black boxes went to Ngalinn; Aitvas Corp. gained in Mainani.

        Each `Influence[]` entry names its own system, and neither the
        destination nor the giver's system can be substituted for it.
        """
        effects = BLACK_BOX_SALVAGE["FactionEffects"]
        assert isinstance(effects, list)
        systems = {
            change.system_address
            for entry in effects
            for change in influence_changes(entry)
        }
        assert systems == {3107509342922, 2557753529034}

    def test_a_faction_effect_with_no_effects_still_yields_influence(self) -> None:
        effects = BLACK_BOX_SALVAGE["FactionEffects"]
        assert isinstance(effects, list)
        assert "Effects" not in effects[1]
        assert influence_changes(effects[1]), "the -1 must not be lost"


class TestAgainstTheCorpus:
    """Every real `(marker, trend)` pair must convert.

    Slow-ish (it reads 713 files) but not marked `db`: it needs no services,
    only the fixtures.
    """

    @staticmethod
    def _pairs() -> Counter[tuple[str | None, str | None]]:
        seen: Counter[tuple[str | None, str | None]] = Counter()
        for path in sorted(JOURNALS.glob("*.log")):
            with path.open(encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if event.get("event") != "MissionCompleted":
                        continue
                    for faction_effect in event.get("FactionEffects") or []:
                        for entry in faction_effect.get("Influence") or []:
                            seen[(entry.get("Influence"), entry.get("Trend"))] += 1
        return seen

    def test_every_pair_in_the_corpus_converts(self) -> None:
        pairs = self._pairs()
        assert pairs, "no MissionCompleted influence entries found in the fixtures"

        unconvertible = {
            pair for pair in pairs if influence_delta(pair[0], pair[1]) is None
        }
        assert not unconvertible, (
            f"these (marker, trend) pairs have no signed value: {sorted(unconvertible)}"
        )

    def test_the_corpus_only_uses_up_good_and_down_bad_for_influence(self) -> None:
        """Documented so a change in the game shows up as a failure.

        `Effects[].Trend` uses all four values; `Influence[].Trend` uses two.
        If that ever stops being true the assumption should be re-examined,
        not silently outgrown — the conversion handles all four either way.
        """
        trends = {trend for _marker, trend in self._pairs()}
        assert trends == {"UpGood", "DownBad"}
