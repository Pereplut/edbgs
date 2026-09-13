"""Conflict parsing, tested against the real corpus rather than by assertion.

Covers the pure half of `FR-BGS-02`: mapping `Conflicts[]` to our enums,
ordering the faction pair canonically, and deciding a winner from won days.
The database half lives in `tests/test_conflicts.py`.

The corpus checks here are the reason `D-30` can claim what it claims. The
spec named three war types and three statuses; the survey of 933 real
conflict entries is what confirmed the war types match exactly and the
statuses do not — the game writes an empty string where we write `resolved`.
Asserting that against the real files means a future game update that adds a
fourth status is caught by a failing test rather than by a silently skipped
conflict.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from edbgs.bgs.conflicts import parse_status, parse_type
from edbgs.ingest.events import ConflictEntry, PositionEvent
from edbgs.models.enums import ConflictStatus, ConflictType

JOURNAL_DIR = Path(__file__).parent / "fixtures" / "journals"


def _conflict_entries() -> list[dict[str, Any]]:
    """Every `Conflicts[]` entry in the corpus, as raw dicts."""
    entries: list[dict[str, Any]] = []
    for path in sorted(JOURNAL_DIR.glob("*.log")):
        with path.open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if '"Conflicts"' not in line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                entries.extend(
                    item for item in event.get("Conflicts", []) if isinstance(item, dict)
                )
    return entries


@pytest.fixture(scope="module")
def corpus_entries() -> list[dict[str, Any]]:
    entries = _conflict_entries()
    if not entries:
        pytest.skip("no journal corpus available")
    return entries


class TestAgainstTheCorpus:
    """What the real data actually contains (`OQ-01` methodology, `D-30`)."""

    def test_every_war_type_maps(self, corpus_entries: list[dict[str, Any]]) -> None:
        unmapped = {
            entry.get("WarType")
            for entry in corpus_entries
            if parse_type(str(entry.get("WarType", ""))) is None
        }
        assert unmapped == set(), f"unmapped WarType values: {unmapped}"

    def test_every_status_maps(self, corpus_entries: list[dict[str, Any]]) -> None:
        unmapped = {
            entry.get("Status")
            for entry in corpus_entries
            if parse_status(str(entry.get("Status", ""))) is None
        }
        assert unmapped == set(), f"unmapped Status values: {unmapped}"

    def test_the_empty_status_is_present_and_means_finished(
        self, corpus_entries: list[dict[str, Any]]
    ) -> None:
        """`D-30`, evidenced.

        The empty status exists in the real data, and the entries carrying
        it are overwhelmingly ones with a decided score — which is what
        justifies reading it as "over" rather than as "unknown".
        """
        empty = [entry for entry in corpus_entries if entry.get("Status") == ""]
        assert empty, "expected finished conflicts in the corpus"
        decided = [
            entry
            for entry in empty
            if entry["Faction1"]["WonDays"] != entry["Faction2"]["WonDays"]
        ]
        assert len(decided) > len(empty) / 2
        assert parse_status("") is ConflictStatus.resolved

    def test_every_entry_parses_into_the_model(
        self, corpus_entries: list[dict[str, Any]]
    ) -> None:
        """Pydantic must accept every real entry, aliases and all."""
        for entry in corpus_entries:
            parsed = ConflictEntry.model_validate(entry)
            assert parsed.faction_1.name
            assert parsed.faction_2.name
            assert parsed.faction_1.won_days >= 0


class TestParsing:
    def test_war_types_are_symbols(self) -> None:
        assert parse_type("war") is ConflictType.war
        assert parse_type("civilwar") is ConflictType.civilwar
        assert parse_type("election") is ConflictType.election

    def test_an_unknown_war_type_is_skipped_not_guessed(self) -> None:
        """A future game update must not be filed as whichever is closest."""
        assert parse_type("skirmish") is None

    def test_an_unknown_status_is_skipped_not_guessed(self) -> None:
        assert parse_status("ceasefire") is None

    def test_statuses_map_including_the_empty_one(self) -> None:
        assert parse_status("pending") is ConflictStatus.pending
        assert parse_status("active") is ConflictStatus.active
        assert parse_status("") is ConflictStatus.resolved

    def test_an_incomplete_entry_is_rejected(self) -> None:
        entry = ConflictEntry.model_validate(
            {"WarType": "war", "Status": "active", "Faction1": {"Name": "A"}}
        )
        assert not entry.is_complete

    def test_position_event_carries_conflicts(self) -> None:
        """The array rides on the same events that carry `Factions[]`."""
        event = PositionEvent.model_validate(
            {
                "timestamp": "2025-12-01T12:00:00Z",
                "event": "FSDJump",
                "StarSystem": "HIP 10050",
                "SystemAddress": 1234,
                "Conflicts": [
                    {
                        "WarType": "civilwar",
                        "Status": "active",
                        "Faction1": {
                            "Name": "HIP 10050 Progressive Party",
                            "Stake": "Spark Passage",
                            "WonDays": 2,
                        },
                        "Faction2": {
                            "Name": "Order of HIP 10050",
                            "Stake": "",
                            "WonDays": 1,
                        },
                    }
                ],
            }
        )
        assert len(event.conflicts) == 1
        conflict = event.conflicts[0]
        assert conflict.is_complete
        assert conflict.faction_1.won_days == 2
        assert conflict.faction_2.stake == ""

    def test_an_event_without_conflicts_has_an_empty_list(self) -> None:
        """Most position events carry none, and that is not a missing field."""
        event = PositionEvent.model_validate(
            {"timestamp": "2025-12-01T12:00:00Z", "event": "Docked"}
        )
        assert event.conflicts == []
