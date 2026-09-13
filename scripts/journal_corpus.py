"""Report on the journal fixture corpus, and pick a minimal covering subset.

The figures in `04-DATA-MODEL.md` "Notes from the sample data" came from this
script. They are claims about 185 MB of data that nobody will re-count by
hand, so they need to stay checkable as the corpus grows — run:

    python scripts/journal_corpus.py

`--select` prints the smallest set of files that between them contain every
whitelisted event present in the corpus. That is what the Phase 2 fast test
tier should assert against: parsing 383,335 lines on every `pytest` run is
not a test suite, it is a build step.

Not imported by the application. Lives in `scripts/` because it is a
development tool, not part of a deployment.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
JOURNAL_DIR = REPO_ROOT / "tests" / "fixtures" / "journals"

# The whitelist from 04-DATA-MODEL.md "Event → table mapping". Anything not
# listed here is dropped at ingest and never stored, so anything not listed
# here is also not worth choosing fixtures for.
WHITELIST: tuple[str, ...] = (
    # Position and system state
    "Location",
    "FSDJump",
    "CarrierJump",
    "Docked",
    "Undocked",
    "SupercruiseExit",
    "ApproachBody",
    # Missions
    "MissionAccepted",
    "MissionCompleted",
    "MissionFailed",
    "MissionAbandoned",
    "Missions",
    # Combat and crime
    "Bounty",
    "FactionKillBond",
    "CapShipBond",
    "RedeemVoucher",
    "PayBounties",
    "PayFines",
    "CommitCrime",
    "Died",
    # Trade and exploration
    "MarketSell",
    "MarketBuy",
    "MultiSellExplorationData",
    "SellExplorationData",
    "SellOrganicData",
    "SellMicroResources",
    "SearchAndRescue",
    "Market",
    # Identity
    "Fileheader",
    "Commander",
    "LoadGame",
    "SquadronStartup",
)


class FileSummary:
    """What one journal file contains, as the corpus report needs it."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.events: Counter[str] = Counter()
        self.lines = 0
        self.unparseable = 0
        self.fids: set[str] = set()
        self.game_versions: set[str] = set()
        self.languages: set[str] = set()
        self.first_event: str | None = None

        with path.open(encoding="utf-8", errors="replace") as handle:
            for raw in handle:
                raw = raw.strip()
                if not raw:
                    continue
                self.lines += 1
                try:
                    event = json.loads(raw)
                except ValueError:
                    self.unparseable += 1
                    continue
                if not isinstance(event, dict):
                    self.unparseable += 1
                    continue

                name = str(event.get("event", "?"))
                self.events[name] += 1
                if self.first_event is None:
                    self.first_event = name
                fid = event.get("FID")
                if isinstance(fid, str):
                    self.fids.add(fid)
                if name == "Fileheader":
                    version = event.get("gameversion")
                    if isinstance(version, str):
                        self.game_versions.add(version)
                if name == "LoadGame":
                    language = event.get("language")
                    if isinstance(language, str):
                        self.languages.add(language)

    @property
    def whitelisted(self) -> set[str]:
        return {name for name in self.events if name in WHITELIST}

    @property
    def size_bytes(self) -> int:
        return self.path.stat().st_size


def load_corpus(directory: Path) -> list[FileSummary]:
    paths = sorted(directory.glob("*.log"))
    if not paths:
        raise SystemExit(f"no journal files found in {directory}")
    return [FileSummary(path) for path in paths]


def report(corpus: list[FileSummary]) -> None:
    events: Counter[str] = Counter()
    fids: Counter[str] = Counter()
    versions: Counter[str] = Counter()
    languages: Counter[str] = Counter()
    lines = unparseable = size = 0
    empty: list[str] = []
    headerless: list[str] = []

    for summary in corpus:
        events.update(summary.events)
        lines += summary.lines
        unparseable += summary.unparseable
        size += summary.size_bytes
        for fid in summary.fids:
            fids[fid] += 1
        for version in summary.game_versions:
            versions[version] += 1
        for language in summary.languages:
            languages[language] += 1
        if summary.lines == 0:
            empty.append(summary.path.name)
        elif summary.first_event != "Fileheader":
            headerless.append(summary.path.name)

    print(
        f"files: {len(corpus):,}  lines: {lines:,}  "
        f"size: {size / 1_048_576:.0f} MB  "
        f"distinct events: {len(events):,}  unparseable: {unparseable}"
    )
    print(f"commanders: {dict(fids)}")
    print(f"languages: {dict(languages)}")

    # FR-ING-15: Live is 4.x. A 3.8.x build here would be a Legacy journal,
    # which must be rejected whole rather than ingested.
    legacy = {v: n for v, n in versions.items() if not v.startswith("4.")}
    print(f"game versions: {len(versions)} distinct, Live-only: {not legacy}")
    if legacy:
        print(f"  NON-LIVE BUILDS PRESENT: {legacy}")

    if empty:
        print(f"empty files ({len(empty)}): {', '.join(empty[:5])}")
    if headerless:
        print(f"files not starting with Fileheader ({len(headerless)}): {headerless[:5]}")

    print("\nwhitelisted events (04-DATA-MODEL.md):")
    for name in WHITELIST:
        count = events[name]
        flag = "" if count else "   <- NOT FIXTURED"
        print(f"  {count:8,}  {name}{flag}")

    missing = [name for name in WHITELIST if not events[name]]
    print(f"\nunfixtured whitelisted events: {missing or 'none'}")


def select(corpus: list[FileSummary]) -> None:
    """Greedy set cover: fewest files that still contain every present event.

    Greedy, not optimal — set cover is NP-hard and the difference between
    "smallest" and "small" does not matter here. Ties break towards the
    smaller file, because the point of the subset is that it is cheap to
    parse.
    """
    present = {name for summary in corpus for name in summary.whitelisted}
    remaining = set(present)
    chosen: list[FileSummary] = []

    while remaining:
        best = max(
            corpus,
            key=lambda s: (len(s.whitelisted & remaining), -s.size_bytes),
        )
        gained = best.whitelisted & remaining
        if not gained:
            break
        chosen.append(best)
        remaining -= gained
        corpus = [s for s in corpus if s is not best]

    total = sum(s.size_bytes for s in chosen)
    print(f"# {len(chosen)} files cover all {len(present)} whitelisted events present")
    print(f"# total {total / 1_048_576:.1f} MB, {sum(s.lines for s in chosen):,} lines")
    for summary in sorted(chosen, key=lambda s: s.path.name):
        print(f"{summary.path.name}  # {summary.lines:,} lines, {len(summary.whitelisted)} events")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--select",
        action="store_true",
        help="print a minimal set of files covering every event present",
    )
    parser.add_argument("--dir", type=Path, default=JOURNAL_DIR)
    args = parser.parse_args(argv)

    corpus = load_corpus(args.dir)
    if args.select:
        select(corpus)
    else:
        report(corpus)
    return 0


if __name__ == "__main__":
    sys.exit(main())
