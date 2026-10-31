"""Synthetic local development dataset.

Implements the `make seed` half of `NFR-OPS-07`: "creates a synthetic
squadron, systems, factions and several ticks for local development", and
06-PLAN.md Phase 9's "produces a usable local dataset from empty in one
command".

    make seed

**Everything here is invented.** It must be, for two reasons beyond taste.
`tests/fixtures/` is not in the repository - it is real commanders'
journals, supplied out of band and deliberately gitignored - so a clone has
nothing to seed *from*; and a dev dataset built from real journals would put
other people's flight history on every contributor's laptop. Every name,
system address and number below is made up, and the system addresses sit in a
band (`9_000_000_000_00x`) that no real `SystemAddress` occupies, so seeded
rows can never be confused with ingested ones.

"Usable" is the bar, and it means more than non-empty rows: the pages have to
*show* something. So this seeds observations either side of several tick
boundaries and then runs the real resolver and the real attribution rollup
over them, rather than writing `presence_tick` and `attribution` by hand. A
seed that inserts its own idea of a derived row teaches you what the seed
thinks, not what the code does - and would keep passing after the derivation
it is standing in for broke.

Not part of a deployment. `scripts/` is where local dev helpers live
(CLAUDE.md "Layout").
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, insert, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.auth.passwords import hash_password
from edbgs.bgs import attribution, resolver
from edbgs.ingest.derive import PARSER_VERSION
from edbgs.logging import configure_logging
from edbgs.models.base import Base
from edbgs.models.bgs import Activity, Tick
from edbgs.models.enums import (
    SOURCE_RANK,
    ActivityType,
    ActivityUnit,
    ObservationSource,
    Role,
    SquadronRelation,
    TickSource,
)
from edbgs.models.galaxy import (
    Faction,
    MonitoredSystem,
    PresenceObservation,
    StarSystem,
    Station,
)
from edbgs.models.identity import Cmdr, User, UserCmdr
from edbgs.models.session import session_scope
from edbgs.models.tenancy import Membership, Squadron, SquadronFaction
from edbgs.settings import get_settings

SEED_EMAIL = "admin@example.test"
SEED_PASSWORD = "seed-password-change-me"  # noqa: S105 - a local dev credential, printed on purpose

# Outside any real `SystemAddress`, so a seeded row is identifiable forever.
SYSTEM_BASE = 9_000_000_000_000

# Four ticks, one per day, each an hour wide - the real detector produces
# windows, not instants (`D-35`), and the pages render them as such.
FIRST_TICK = datetime(2026, 10, 20, 16, 0, tzinfo=UTC)
TICK_COUNT = 4


@dataclass(frozen=True)
class SeededSystem:
    address: int
    name: str


SYSTEMS = (
    SeededSystem(SYSTEM_BASE + 1, "Sich Prime"),
    SeededSystem(SYSTEM_BASE + 2, "Khortytsia"),
    SeededSystem(SYSTEM_BASE + 3, "Chaika Reach"),
)

HOME_FACTION = "Sich Cooperative"
RIVAL_FACTION = "Consolidated Holdings"
THIRD_FACTION = "Reach Freeholders"

# Influence per (system, faction) at each tick, as a table rather than a
# formula: a reader should be able to see what the pages will show, and a
# generated curve would make "is this number right" unanswerable. Rows sum to
# roughly 1.0 per system per tick, as real influence does.
INFLUENCE: dict[str, tuple[float, ...]] = {
    HOME_FACTION: (0.412, 0.428, 0.441, 0.465),
    RIVAL_FACTION: (0.388, 0.372, 0.361, 0.338),
    THIRD_FACTION: (0.200, 0.200, 0.198, 0.197),
}


async def is_empty(session: AsyncSession) -> bool:
    """True when nothing of ours is in the database yet.

    Checked against the tables a seed would collide with rather than all of
    them: `alembic_version` is always populated, and a migrated-but-unused
    database is exactly the state this script is for.
    """
    for model in (User, Squadron, StarSystem, Tick):
        count = (
            await session.execute(select(func.count()).select_from(model))
        ).scalar_one()
        if int(count):
            return False
    return True


async def wipe(session: AsyncSession) -> int:
    """Truncate every application table, leaving schema and migrations intact.

    Driven off `Base.metadata` rather than a hand-kept list, which would rot
    the first time a phase adds a table and leave `--force` colliding with
    whatever it forgot. `alembic_version` is excluded deliberately: the schema
    is not being rebuilt, only emptied, and dropping the version row would
    make the database claim it had never been migrated.

    `raw_event`'s partitions are emptied by cascade from the parent rather
    than named one by one, and they are not dropped — a partition is schema,
    and this clears data.
    """
    names = [
        table.name
        for table in Base.metadata.sorted_tables
        if table.name != "alembic_version"
    ]
    quoted = ", ".join('"' + name + '"' for name in names)
    # One statement: TRUNCATE takes a list, which sidesteps any ordering
    # question between tables that reference each other.
    await session.execute(text("TRUNCATE " + quoted + " RESTART IDENTITY CASCADE"))
    return len(names)


async def seed(session: AsyncSession) -> dict[str, int]:
    """Write the dataset. Caller handles emptiness checks and commit."""
    counts: dict[str, int] = {}

    # --- identity ---------------------------------------------------------
    user = User(
        email=SEED_EMAIL,
        display_name="Seed Admin",
        password_hash=hash_password(SEED_PASSWORD),
        is_global_admin=True,
        privacy_notice_version=get_settings().privacy_notice_version,
        # Acknowledged, so the seeded admin can upload immediately — an
        # unacknowledged account is refused at `/upload` (`NFR-PRIV-04`), and
        # a dev dataset you cannot upload into is half a dataset.
        privacy_notice_accepted_at=datetime.now(UTC),
    )
    session.add(user)
    await session.flush()

    cmdr = Cmdr(fid="F9900001", name="CMDR Seed")
    session.add(cmdr)
    await session.flush()
    session.add(UserCmdr(cmdr_id=cmdr.id, user_id=user.id))

    # --- factions ---------------------------------------------------------
    factions: dict[str, int] = {}
    for name in (HOME_FACTION, RIVAL_FACTION, THIRD_FACTION):
        faction = Faction(name=name)
        session.add(faction)
        await session.flush()
        factions[name] = faction.id
    counts["factions"] = len(factions)

    # --- squadron ---------------------------------------------------------
    squadron = Squadron(
        name="Sich Test Wing",
        slug="sich-test-wing",
        home_faction_id=factions[HOME_FACTION],
    )
    session.add(squadron)
    await session.flush()
    session.add(
        SquadronFaction(
            squadron_id=squadron.id,
            faction_id=factions[HOME_FACTION],
            relation=SquadronRelation.home,
        )
    )
    session.add(
        SquadronFaction(
            squadron_id=squadron.id,
            faction_id=factions[RIVAL_FACTION],
            relation=SquadronRelation.hostile,
        )
    )
    session.add(
        Membership(user_id=user.id, squadron_id=squadron.id, role=Role.admiral)
    )

    # --- systems, stations, monitoring ------------------------------------
    for index, system in enumerate(SYSTEMS):
        session.add(
            StarSystem(
                system_address=system.address,
                name=system.name,
                x=float(index * 10),
                y=0.0,
                z=float(index * -4),
                population=1_500_000 + index * 250_000,
                allegiance="Independent",
                government="Cooperative",
                security="Medium",
                controlling_faction_id=factions[HOME_FACTION],
            )
        )
        session.add(
            Station(
                market_id=4_900_000_000 + index,
                name=f"{system.name} Hub",
                system_address=system.address,
                controlling_faction_id=factions[HOME_FACTION],
                is_carrier=False,
            )
        )
        session.add(
            MonitoredSystem(squadron_id=squadron.id, system_address=system.address)
        )
    counts["systems"] = len(SYSTEMS)

    # --- ticks ------------------------------------------------------------
    ticks: list[Tick] = []
    for day in range(TICK_COUNT):
        start = FIRST_TICK + timedelta(days=day)
        tick = Tick(
            window_start=start,
            window_end=start + timedelta(hours=1),
            detected_at=start + timedelta(minutes=30),
            source=TickSource.inferred,
            confidence=0.7,
            systems_agreeing=len(SYSTEMS),
        )
        session.add(tick)
        ticks.append(tick)
    await session.flush()
    counts["ticks"] = len(ticks)

    # --- observations -----------------------------------------------------
    # One per faction per system per tick, stamped *inside* each tick's
    # window. `resolve_tick` selects on `window_start <= observed_at <
    # window_end`, so an observation outside every window resolves to nothing
    # at all — which is how the first version of this script produced 36
    # observations and zero `presence_tick` cells while reporting success.
    # Running the real resolver here is what caught it; a seed that wrote
    # `presence_tick` itself would have looked fine and taught nobody.
    observations = 0
    for tick_index, tick in enumerate(ticks):
        observed_at = tick.window_start + timedelta(minutes=20)
        for system in SYSTEMS:
            for name, series in INFLUENCE.items():
                session.add(
                    PresenceObservation(
                        system_address=system.address,
                        faction_id=factions[name],
                        influence=series[tick_index],
                        state="None",
                        active_states=[],
                        pending_states=[],
                        recovering_states=[],
                        happiness="$Faction_HappinessBand2;",
                        is_controlling=name == HOME_FACTION,
                        observed_at=observed_at,
                        source=ObservationSource.journal,
                        source_rank=SOURCE_RANK[ObservationSource.journal],
                        cmdr_id=cmdr.id,
                        parser_version=PARSER_VERSION,
                    )
                )
                observations += 1
    counts["observations"] = observations

    # --- activity ---------------------------------------------------------
    # Enough to give the attribution panel something to explain, and
    # deliberately not in every tick: a tick with no activity showing its
    # whole delta as residual is a case worth being able to look at
    # (06-PLAN.md Phase 6).
    activities = 0
    for tick in ticks[1:]:
        for system in SYSTEMS[:2]:
            session.add(
                Activity(
                    cmdr_id=cmdr.id,
                    tick_id=tick.id,
                    system_address=system.address,
                    beneficiary_faction_id=factions[HOME_FACTION],
                    harmed_faction_id=factions[RIVAL_FACTION],
                    activity_type=ActivityType.mission_completed,
                    magnitude=3.0,
                    unit=ActivityUnit.occurrences,
                    occurred_at=tick.window_start - timedelta(hours=2),
                    parser_version=PARSER_VERSION,
                )
            )
            activities += 1
    counts["activities"] = activities

    await session.flush()

    # --- derive, using the real code --------------------------------------
    resolved = await resolver.resolve_all(session)
    counts["presence_tick_cells"] = sum(result.cells_resolved for result in resolved)
    attributed = await attribution.attribute_all(session)
    counts["attribution_cells"] = sum(result.cells for result in attributed)

    return counts


async def seed_scale(
    session: AsyncSession, *, systems: int, months: int, attribute: bool
) -> dict[str, int]:
    """A load-test-sized dataset: `NFR-PERF-01`'s "200 monitored systems and
    12 months of ticks".

    Separate from `seed()` rather than a parameter on it because the two have
    different jobs. `seed()` is a dataset a human reads, with influence values
    written out as a table so the pages can be checked by eye. This one exists
    to be *big*, and nothing in it is worth reading - which is why it inserts
    in bulk rather than through the ORM: 200 systems x 4 factions x 365 ticks
    is roughly 292,000 observations, and `session.add` per row would take
    longer than the measurement it is setting up for.

    Influence is a deterministic walk rather than random, so two runs produce
    the same database and a regression in a measured query cannot be blamed on
    different data.

    `attribute` is off by default: `attribute_all` over 365 ticks roughly
    triples generation time, and the page `NFR-PERF-01` measures
    (`/systems/{address}`) renders no attribution. Pass it when measuring the
    panels instead.
    """
    counts: dict[str, int] = {}

    user = User(
        email=SEED_EMAIL,
        display_name="Seed Admin",
        password_hash=hash_password(SEED_PASSWORD),
        is_global_admin=True,
        privacy_notice_version=get_settings().privacy_notice_version,
        privacy_notice_accepted_at=datetime.now(UTC),
    )
    session.add(user)
    await session.flush()

    cmdr = Cmdr(fid="F9900001", name="CMDR Seed")
    session.add(cmdr)
    await session.flush()
    session.add(UserCmdr(cmdr_id=cmdr.id, user_id=user.id))

    # A pool rather than one set per system: factions genuinely span systems,
    # and it gives the faction pages something to be slow about too.
    faction_pool = max(8, systems // 5)
    faction_ids: list[int] = []
    for index in range(faction_pool):
        faction = Faction(name=f"Load Faction {index:04d}")
        session.add(faction)
        await session.flush()
        faction_ids.append(faction.id)
    counts["factions"] = len(faction_ids)

    squadron = Squadron(
        name="Sich Load Wing",
        slug="sich-load-wing",
        home_faction_id=faction_ids[0],
    )
    session.add(squadron)
    await session.flush()
    session.add(
        SquadronFaction(
            squadron_id=squadron.id,
            faction_id=faction_ids[0],
            relation=SquadronRelation.home,
        )
    )
    session.add(Membership(user_id=user.id, squadron_id=squadron.id, role=Role.admiral))

    # Each system gets four factions from the pool, chosen by stride so the
    # home faction is present in many systems (which is what makes the
    # monitored-systems page and the faction page realistic).
    addresses: list[int] = []
    cells: list[tuple[int, int]] = []
    for index in range(systems):
        address = SYSTEM_BASE + 1000 + index
        addresses.append(address)
        chosen = [faction_ids[0]] + [
            faction_ids[(index * 3 + offset) % faction_pool] for offset in (1, 2, 3)
        ]
        for faction_id in dict.fromkeys(chosen):
            cells.append((address, faction_id))
    counts["systems"] = len(addresses)
    counts["cells"] = len(cells)

    await session.execute(
        insert(StarSystem),
        [
            {
                "system_address": address,
                "name": f"Load System {index:04d}",
                "x": float(index),
                "y": 0.0,
                "z": 0.0,
                "population": 1_000_000,
                "allegiance": "Independent",
                "government": "Cooperative",
                "security": "Medium",
                "controlling_faction_id": faction_ids[0],
            }
            for index, address in enumerate(addresses)
        ],
    )
    await session.execute(
        insert(MonitoredSystem),
        [{"squadron_id": squadron.id, "system_address": a} for a in addresses],
    )
    await session.execute(
        insert(Station),
        [
            {
                "market_id": 4_800_000_000 + index,
                "name": f"Load Hub {index:04d}",
                "system_address": address,
                "controlling_faction_id": faction_ids[0],
                "is_carrier": False,
            }
            for index, address in enumerate(addresses)
        ],
    )

    # One tick per day. A real day sometimes holds two (`D-35`), but one per
    # day is the right order of magnitude and keeps the windows trivially
    # non-overlapping, which the exclusion constraint requires.
    tick_count = max(1, round(months * 30.44))
    first = datetime.now(UTC).replace(
        hour=16, minute=0, second=0, microsecond=0
    ) - timedelta(days=tick_count)
    tick_rows = [
        {
            "window_start": first + timedelta(days=day),
            "window_end": first + timedelta(days=day, hours=1),
            "detected_at": first + timedelta(days=day, minutes=30),
            "source": TickSource.inferred,
            "confidence": 0.7,
            "systems_agreeing": min(systems, 20),
        }
        for day in range(tick_count)
    ]
    await session.execute(insert(Tick), tick_rows)
    counts["ticks"] = tick_count

    tick_ids = list(
        (
            await session.execute(select(Tick.id, Tick.window_start).order_by(Tick.window_start))
        ).all()
    )
    await session.commit()

    # Observations, in chunks. One per cell per tick, stamped inside the
    # window - outside it they resolve to nothing, which is the mistake the
    # small seed already made once.
    observations = 0
    chunk: list[dict[str, object]] = []
    for day, (_tick_id, window_start) in enumerate(tick_ids):
        observed_at = window_start + timedelta(minutes=20)
        for cell_index, (address, faction_id) in enumerate(cells):
            # Deterministic sawtooth around 0.25: no RNG, so two runs of the
            # generator produce byte-identical data and a slow query cannot be
            # explained away as a different dataset.
            influence = 0.25 + 0.02 * (((day + cell_index) % 11) - 5) / 5.0
            chunk.append(
                {
                    "system_address": address,
                    "faction_id": faction_id,
                    "influence": round(influence, 4),
                    "state": "None",
                    "active_states": [],
                    "pending_states": [],
                    "recovering_states": [],
                    "happiness": "$Faction_HappinessBand2;",
                    "is_controlling": faction_id == faction_ids[0],
                    "observed_at": observed_at,
                    "source": ObservationSource.journal,
                    "source_rank": SOURCE_RANK[ObservationSource.journal],
                    "cmdr_id": cmdr.id,
                    "parser_version": PARSER_VERSION,
                }
            )
            observations += 1
        if len(chunk) >= 20_000:
            await session.execute(insert(PresenceObservation), chunk)
            await session.commit()
            chunk = []
            print(f"  ... {observations} observations", flush=True)
    if chunk:
        await session.execute(insert(PresenceObservation), chunk)
        await session.commit()
    counts["observations"] = observations

    print("  resolving ticks ...", flush=True)
    resolved = await resolver.resolve_all(session)
    counts["presence_tick_cells"] = sum(result.cells_resolved for result in resolved)
    await session.commit()

    if attribute:
        print("  attributing ticks ...", flush=True)
        attributed = await attribution.attribute_all(session)
        counts["attribution_cells"] = sum(result.cells for result in attributed)
        await session.commit()

    return counts


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="seed",
        description="Create a synthetic local dataset (NFR-OPS-07).",
    )
    parser.add_argument(
        "--scale",
        action="store_true",
        help=(
            "generate a load-test dataset instead of the readable one "
            "(NFR-PERF-01). Slow and large; see --systems and --months."
        ),
    )
    parser.add_argument("--systems", type=int, default=200)
    parser.add_argument("--months", type=int, default=12)
    parser.add_argument(
        "--attribute",
        action="store_true",
        help=(
            "also run the attribution rollup over the scaled dataset. Roughly "
            "triples generation time and the system page renders none of it."
        ),
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "TRUNCATE every application table, then seed. Off by default and "
            "destructive on purpose: this writes a known-password admin "
            "account, and doing that to a real deployment by accident would "
            "be a security incident."
        ),
    )
    args = parser.parse_args(argv)

    configure_logging("INFO")
    settings = get_settings()

    async with session_scope(settings.database_url) as session:
        populated = not await is_empty(session)
        if populated and not args.force:
            print(
                "refusing to seed: the database already holds users, squadrons, "
                "systems or ticks.\n"
                "This would add an admin account whose password is published in "
                "scripts/seed.py.\n"
                "Pass --force (`make reseed`) to TRUNCATE everything and seed "
                "afresh, if this really is a throwaway local database.",
                file=sys.stderr,
            )
            return 1

        if populated:
            # Only when there is something to clear, so the common case — a
            # freshly migrated database — never runs a destructive statement.
            emptied = await wipe(session)
            print(f"--force: truncated {emptied} tables.")

        if args.scale:
            print(
                f"Generating a load dataset: {args.systems} systems, "
                f"{args.months} months. This takes a while.",
                flush=True,
            )
            counts = await seed_scale(
                session,
                systems=args.systems,
                months=args.months,
                attribute=args.attribute,
            )
        else:
            counts = await seed(session)
        await session.commit()

    print("Seeded:")
    for key, value in counts.items():
        print(f"  {key}: {value}")
    print()
    print(f"  Sign in at /login as {SEED_EMAIL} / {SEED_PASSWORD}")
    # There is no bare `/squadrons/<slug>` route - the squadron surfaces are
    # its sub-pages - so this links where the seeded BGS data actually shows.
    print("  Squadron: Sich Test Wing (/squadrons/sich-test-wing/systems)")
    print("  Ticks and influence deltas: /ticks")
    print()
    # `.env.example` says this, but someone who just ran `make seed` is about
    # to try logging in, and the failure is opaque: the session cookie is
    # Secure by default, so over plain HTTP the browser never sends it back
    # and the login POST fails CSRF with "This form expired" - which reads
    # like a seed problem and is not.
    print("  Running the app outside Compose, over plain HTTP? Set")
    print("  EDBGS_SESSION_COOKIE_SECURE=false or you cannot sign in.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
