"""Generate the journal fixtures the real corpus cannot supply.

Three of Phase 2's acceptance criteria need journals that nobody in this
squadron has produced, and that no amount of playing will produce on demand:

- a **Legacy (3.8)** journal, for `FR-ING-15`'s whole-file rejection. The
  corpus is 713 files across 16 game builds and every one is Live 4.x, which
  is what you would expect — Legacy has been a separate, dwindling client
  since the split.
- a **matched English / non-English pair**, for `FR-ING-17`. Every file in
  the corpus is `English/UK`. The requirement is that two clients reporting
  the same events in different languages produce the same rows, and only a
  pair can show that.
- an **oversized** file, for `FR-ING-01`'s per-file cap. Committing a 5 MB
  fixture to prove a size check would be silly; it is generated.

These are synthesised, and a synthesised fixture proves the *code*, not the
game. They are built from a real event taken from the corpus (`HR 415`,
`Journal.2025-02-28T193932.01.log`) so the shapes are genuine even though the
files are not.

Run from the repository root:

    python scripts/make_synthetic_fixtures.py
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
OUTPUT_DIR = REPO_ROOT / "tests" / "fixtures" / "synthetic"

LIVE_VERSION = "4.3.1.0"
LEGACY_VERSION = "3.8.0.407"

FID = "F9000001"
CMDR_NAME = "Fixture"

SYSTEM_NAME = "HR 415"
SYSTEM_ADDRESS = 1178691684707

# Taken verbatim from the corpus, so the field shapes are the game's rather
# than something plausible-looking that was typed here.
FACTIONS: list[dict[str, Any]] = [
    {
        "Name": "Confederacy of Kutnal",
        "FactionState": "None",
        "Government": "Confederacy",
        "Influence": 0.083333,
        "Allegiance": "Federation",
        "Happiness": "$Faction_HappinessBand2;",
        "Happiness_Localised": "Happy",
        "MyReputation": 0.0,
    },
    {
        "Name": "Movement for Zoquala Future",
        "FactionState": "CivilUnrest",
        "Government": "Democracy",
        "Influence": 0.106151,
        "Allegiance": "Federation",
        "Happiness": "$Faction_HappinessBand2;",
        "Happiness_Localised": "Happy",
        "MyReputation": 0.0,
        "ActiveStates": [{"State": "CivilUnrest"}],
    },
    {
        "Name": "Errantry Alliance of Narvert",
        "FactionState": "None",
        "Government": "Democracy",
        "Influence": 0.590278,
        "Allegiance": "Independent",
        "Happiness": "$Faction_HappinessBand2;",
        "Happiness_Localised": "Happy",
        "MyReputation": 0.0,
    },
]

# Ukrainian display text for the same symbols. The point of the pair is that
# every *key* below is identical to the English file's and only the
# `*_Localised` values differ — if anything keys on the translation, the two
# files produce different rows and the test fails.
UKRAINIAN: dict[str, str] = {
    "SystemEconomy_Localised": "Видобуток",
    "SystemSecondEconomy_Localised": "Переробка",
    "SystemGovernment_Localised": "Демократія",
    "SystemSecurity_Localised": "Низька безпека",
    "Happiness_Localised": "Щасливі",
}


def _header(*, timestamp: str, version: str, part: int = 1, language: str) -> dict[str, Any]:
    return {
        "timestamp": timestamp,
        "event": "Fileheader",
        "part": part,
        "language": language,
        "Odyssey": True,
        "gameversion": version,
        "build": "r000000/r0 ",
    }


def _jump(timestamp: str, *, localised: bool) -> dict[str, Any]:
    factions: list[dict[str, Any]] = []
    for faction in FACTIONS:
        entry = dict(faction)
        if localised:
            entry["Happiness_Localised"] = UKRAINIAN["Happiness_Localised"]
        factions.append(entry)

    event: dict[str, Any] = {
        "timestamp": timestamp,
        "event": "FSDJump",
        "StarSystem": SYSTEM_NAME,
        "SystemAddress": SYSTEM_ADDRESS,
        "StarPos": [-87.875, -61.59375, -78.75],
        "SystemAllegiance": "Independent",
        "SystemEconomy": "$economy_Extraction;",
        "SystemEconomy_Localised": (
            UKRAINIAN["SystemEconomy_Localised"] if localised else "Extraction"
        ),
        "SystemSecondEconomy": "$economy_Refinery;",
        "SystemSecondEconomy_Localised": (
            UKRAINIAN["SystemSecondEconomy_Localised"] if localised else "Refinery"
        ),
        "SystemGovernment": "$government_Democracy;",
        "SystemGovernment_Localised": (
            UKRAINIAN["SystemGovernment_Localised"] if localised else "Democracy"
        ),
        "SystemSecurity": "$SYSTEM_SECURITY_low;",
        "SystemSecurity_Localised": (
            UKRAINIAN["SystemSecurity_Localised"] if localised else "Low Security"
        ),
        "Population": 169628655,
        "SystemFaction": {"Name": "Errantry Alliance of Narvert"},
        "Factions": factions,
    }
    return event


def _identity(timestamp: str) -> list[dict[str, Any]]:
    return [
        {"timestamp": timestamp, "event": "Commander", "FID": FID, "Name": CMDR_NAME},
        {
            "timestamp": timestamp,
            "event": "LoadGame",
            "FID": FID,
            "Commander": CMDR_NAME,
            # Present so the stripping rule has something to strip; if any of
            # these ever reaches the database the privacy test fails
            # (`NFR-PRIV-01`, CLAUDE.md domain rule 6).
            "Credits": 1234567890,
            "Loan": 0,
            "Ship": "Python",
            "ShipID": 7,
            "FuelLevel": 32.0,
            "GameMode": "Solo",
        },
    ]


def write(path: Path, events: list[dict[str, Any]]) -> None:
    path.write_text(
        "\n".join(json.dumps(event, ensure_ascii=False) for event in events) + "\n",
        encoding="utf-8",
    )
    print(f"wrote {path.relative_to(REPO_ROOT)} ({len(events)} events)")


def main() -> int:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    # --- FR-ING-15: a Legacy journal, rejected whole -----------------------
    write(
        OUTPUT_DIR / "Journal.legacy.log",
        [
            _header(
                timestamp="2025-02-28T19:00:00Z",
                version=LEGACY_VERSION,
                language="English/UK",
            ),
            *_identity("2025-02-28T19:00:01Z"),
            _jump("2025-02-28T19:10:16Z", localised=False),
        ],
    )

    # --- FR-ING-17: the same session from two language clients -------------
    write(
        OUTPUT_DIR / "Journal.english.log",
        [
            _header(
                timestamp="2025-02-28T19:00:00Z",
                version=LIVE_VERSION,
                language="English/UK",
            ),
            *_identity("2025-02-28T19:00:01Z"),
            _jump("2025-02-28T19:10:16Z", localised=False),
        ],
    )
    write(
        OUTPUT_DIR / "Journal.ukrainian.log",
        [
            _header(
                timestamp="2025-02-28T20:00:00Z",
                version=LIVE_VERSION,
                language="Ukrainian/UA",
            ),
            *_identity("2025-02-28T20:00:01Z"),
            # A different timestamp on purpose: two clients did not observe
            # the same instant, and the derived rows must still agree on
            # every key. Same timestamp would let a dedup collision hide a
            # localisation bug.
            _jump("2025-02-28T20:10:16Z", localised=True),
        ],
    )

    # --- FR-ING-09 / 06-PLAN "reverse order": two halves of one session ----
    # The Bounty carries no system of its own, so it can only be placed from
    # the timeline written by the *other* file (`AS-03`).
    write(
        OUTPUT_DIR / "Journal.session-a.log",
        [
            _header(
                timestamp="2025-03-01T10:00:00Z",
                version=LIVE_VERSION,
                language="English/UK",
            ),
            *_identity("2025-03-01T10:00:01Z"),
            _jump("2025-03-01T10:05:00Z", localised=False),
        ],
    )
    write(
        OUTPUT_DIR / "Journal.session-b.log",
        [
            _header(
                timestamp="2025-03-01T11:00:00Z",
                version=LIVE_VERSION,
                part=2,
                language="English/UK",
            ),
            *_identity("2025-03-01T11:00:01Z"),
            {
                "timestamp": "2025-03-01T11:05:00Z",
                "event": "Bounty",
                "Rewards": [{"Faction": "Errantry Alliance of Narvert", "Reward": 12345}],
                "PilotName": "$npc_name_decorate:#name=Fixture;",
                "PilotName_Localised": "Fixture",
                "Target": "sidewinder",
                "TotalReward": 12345,
                "VictimFaction": "Confederacy of Kutnal",
            },
        ],
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
