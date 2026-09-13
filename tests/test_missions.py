"""Mission lifecycle, effects and activity derivation.

Covers four Phase 5 acceptance bullets:

- a mission accepted in one file and completed in another is a single
  `completed` record with effects attributed to the completion tick;
- the same holds in reverse order;
- a mission with no resolution is `expired` after `expires_at + 10 days`,
  **not before**;
- a `MissionCompleted` with no matching accept is stored with
  `origin_unknown = true`.

Plus the activity mapping, including `D-21`'s rule that a redeemed voucher
credits the station's faction rather than the issuing one.

Requires a real Postgres — marked `db`.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.bgs import resolver
from edbgs.ingest.missions import expire_missions
from edbgs.ingest.pipeline import get_or_create_cmdr, ingest_journal_file
from edbgs.models.bgs import Activity, Mission, MissionEffect, Tick
from edbgs.models.enums import ActivityType, MissionState, TickSource
from edbgs.models.galaxy import Faction, MonitoredSystem, Station
from edbgs.models.identity import Cmdr
from ingest_fixtures import make_squadron

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

SYSTEM = 5069000287593
MARKET = 128666762
FID = "F7000001"
ACCEPTED_AT = datetime(2026, 3, 1, 10, 0, tzinfo=UTC)
COMPLETED_AT = datetime(2026, 3, 4, 18, 0, tzinfo=UTC)
EXPIRY = datetime(2026, 3, 20, 10, 0, tzinfo=UTC)


def _line(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload).encode("utf-8") + b"\n"


def _header(timestamp: str, part: int = 1) -> dict[str, Any]:
    return {
        "timestamp": timestamp,
        "event": "Fileheader",
        "part": part,
        "gameversion": "4.3.1.0",
        "build": "r1/r0 ",
        "language": "English/UK",
    }


def _identity(timestamp: str) -> list[dict[str, Any]]:
    return [
        {"timestamp": timestamp, "event": "Commander", "FID": FID, "Name": "Fixture"},
        {"timestamp": timestamp, "event": "LoadGame", "FID": FID, "Commander": "Fixture"},
    ]


def _position(timestamp: str) -> dict[str, Any]:
    """A `Docked`, so the timeline can place events that carry no system."""
    return {
        "timestamp": timestamp,
        "event": "Docked",
        "StarSystem": "Mainani",
        "SystemAddress": SYSTEM,
        "MarketID": MARKET,
        "StationName": "Test Dock",
        "StationType": "Coriolis",
        "StationFaction": {"Name": "Station Faction"},
    }


ACCEPT: dict[str, Any] = {
    "timestamp": ACCEPTED_AT.isoformat().replace("+00:00", "Z"),
    "event": "MissionAccepted",
    "MissionID": 900001,
    "Name": "Mission_Courier_name",
    "LocalisedName": "Courier Job",
    "Faction": "Giver Faction",
    "DestinationSystem": "Ngalinn",
    "Expiry": EXPIRY.isoformat().replace("+00:00", "Z"),
    "Influence": "++",
    "Reputation": "++",
}

COMPLETE: dict[str, Any] = {
    "timestamp": COMPLETED_AT.isoformat().replace("+00:00", "Z"),
    "event": "MissionCompleted",
    "MissionID": 900001,
    "Name": "Mission_Courier_name",
    "Faction": "Giver Faction",
    "DestinationSystem": "Ngalinn",
    "FactionEffects": [
        {
            "Faction": "Giver Faction",
            "Effects": [
                {"Effect": "$MISSIONUTIL_Interaction_Summary_EP_up;", "Trend": "UpGood"}
            ],
            "Influence": [{"SystemAddress": SYSTEM, "Trend": "UpGood", "Influence": "++"}],
        },
        {
            # No `Effects` at all — the case that breaks anything signing the
            # influence from `Effects[].Trend` (`D-22`).
            "Faction": "Rival Faction",
            "Influence": [
                {"SystemAddress": SYSTEM, "Trend": "DownBad", "Influence": "+"}
            ],
        },
    ],
}


def _file(events: list[dict[str, Any]], *, part: int = 1) -> bytes:
    first = str(events[0]["timestamp"])
    body = [_header(first, part), *_identity(first), *events]
    return b"".join(_line(event) for event in body)


ACCEPT_FILE = _file([_position(str(ACCEPT["timestamp"])), ACCEPT], part=1)
COMPLETE_FILE = _file([_position(str(COMPLETE["timestamp"])), COMPLETE], part=2)


async def _ingest(session: AsyncSession, data: bytes, name: str) -> None:
    cmdr = await get_or_create_cmdr(session, FID, "Fixture")
    await session.flush()
    await ingest_journal_file(
        session, filename=name, data=data, uploaded_by=None, cmdr=cmdr
    )
    await session.commit()


class TestMissionAcrossFiles:
    """"A mission accepted in one uploaded file and completed in another is a
    single `completed` record with effects attributed to the completion
    tick." (06-PLAN.md Phase 5, `UC-09`)
    """

    async def test_forwards(self, ingest_db: AsyncSession) -> None:
        await make_squadron(ingest_db, monitors={SYSTEM})

        await _ingest(ingest_db, ACCEPT_FILE, "accept.log")
        await _ingest(ingest_db, COMPLETE_FILE, "complete.log")

        missions = (await ingest_db.execute(select(Mission))).scalars().all()
        assert len(missions) == 1, "one record, not one per file"
        mission = missions[0]
        assert mission.state is MissionState.completed
        assert mission.origin_unknown is False
        assert mission.accepted_at == ACCEPTED_AT
        assert mission.resolved_at == COMPLETED_AT
        assert mission.expires_at == EXPIRY

        effects = (await ingest_db.execute(select(MissionEffect))).scalars().all()
        assert len(effects) == 2
        by_delta = sorted(effect.influence_delta for effect in effects)
        assert by_delta == [-1, 2], "signed from Influence[].Trend (D-22)"

    async def test_reverse_order(self, ingest_db: AsyncSession) -> None:
        """"The same holds when the files are uploaded in reverse order."

        `UC-09` 5: the completion is recorded first with `origin_unknown =
        true`, and the later accept backfills the origin **without changing
        attribution**.
        """
        await make_squadron(ingest_db, monitors={SYSTEM})

        await _ingest(ingest_db, COMPLETE_FILE, "complete.log")

        mid = (await ingest_db.execute(select(Mission))).scalars().one()
        assert mid.state is MissionState.completed
        assert mid.origin_unknown is True
        resolved_before = mid.resolved_at

        await _ingest(ingest_db, ACCEPT_FILE, "accept.log")

        missions = (await ingest_db.execute(select(Mission))).scalars().all()
        assert len(missions) == 1
        mission = missions[0]
        assert mission.state is MissionState.completed, "the accept must not undo it"
        assert mission.origin_unknown is False, "the origin is backfilled"
        assert mission.accepted_at == ACCEPTED_AT
        assert mission.expires_at == EXPIRY
        # Attribution is unchanged: the completion timestamp still decides.
        assert mission.resolved_at == resolved_before

        effects = (await ingest_db.execute(select(MissionEffect))).scalars().all()
        assert sorted(effect.influence_delta for effect in effects) == [-1, 2]

    async def test_both_orders_agree(self, ingest_db: AsyncSession) -> None:
        """The two orders must produce the same row, not merely a valid one."""
        from sqlalchemy import text

        async def snapshot() -> list[tuple[object, ...]]:
            rows = await ingest_db.execute(
                select(
                    Mission.state,
                    Mission.origin_unknown,
                    Mission.accepted_at,
                    Mission.resolved_at,
                    Mission.expires_at,
                )
            )
            return [tuple(row) for row in rows]

        await make_squadron(ingest_db, monitors={SYSTEM})
        await _ingest(ingest_db, ACCEPT_FILE, "accept.log")
        await _ingest(ingest_db, COMPLETE_FILE, "complete.log")
        forwards = await snapshot()

        await ingest_db.execute(
            text(
                "TRUNCATE activity, mission_effect, mission, raw_event, "
                "cmdr_location_history, presence_observation, journal_file "
                "RESTART IDENTITY CASCADE"
            )
        )
        await ingest_db.commit()

        await _ingest(ingest_db, COMPLETE_FILE, "complete.log")
        await _ingest(ingest_db, ACCEPT_FILE, "accept.log")
        backwards = await snapshot()

        assert backwards == forwards


class TestOriginUnknown:
    """"A `MissionCompleted` with no matching accept is stored with
    `origin_unknown = true`." (06-PLAN.md Phase 5, `FR-ATR-06`)
    """

    async def test_a_completion_alone_is_still_recorded(
        self, ingest_db: AsyncSession
    ) -> None:
        await make_squadron(ingest_db, monitors={SYSTEM})
        await _ingest(ingest_db, COMPLETE_FILE, "complete.log")

        mission = (await ingest_db.execute(select(Mission))).scalars().one()
        assert mission.state is MissionState.completed
        assert mission.origin_unknown is True
        assert mission.accepted_at is None
        # It is recorded, not discarded: the effects are real influence.
        assert (
            await ingest_db.execute(select(func.count()).select_from(MissionEffect))
        ).scalar_one() == 2


class TestExpiry:
    """"A mission with no resolution is `expired` after `expires_at + 10
    days`, **not before**." (06-PLAN.md Phase 5, `FR-ATR-05`, `AS-04`)
    """

    async def test_not_before_the_grace_period(self, ingest_db: AsyncSession) -> None:
        await make_squadron(ingest_db, monitors={SYSTEM})
        await _ingest(ingest_db, ACCEPT_FILE, "accept.log")

        # The day after expiry: still live, because the grace period runs
        # from the expiry, not to it.
        expired = await expire_missions(ingest_db, now=EXPIRY + timedelta(days=1))
        await ingest_db.commit()
        assert expired == []

        # Nine days after: still not.
        expired = await expire_missions(ingest_db, now=EXPIRY + timedelta(days=9))
        await ingest_db.commit()
        assert expired == []

        mission = (await ingest_db.execute(select(Mission))).scalars().one()
        assert mission.state is MissionState.accepted

    async def test_after_the_grace_period(self, ingest_db: AsyncSession) -> None:
        await make_squadron(ingest_db, monitors={SYSTEM})
        await _ingest(ingest_db, ACCEPT_FILE, "accept.log")

        expired = await expire_missions(
            ingest_db, now=EXPIRY + timedelta(days=10, minutes=1)
        )
        await ingest_db.commit()

        assert len(expired) == 1
        mission = (await ingest_db.execute(select(Mission))).scalars().one()
        assert mission.state is MissionState.expired

    async def test_a_resolved_mission_is_never_expired(
        self, ingest_db: AsyncSession
    ) -> None:
        await make_squadron(ingest_db, monitors={SYSTEM})
        await _ingest(ingest_db, ACCEPT_FILE, "accept.log")
        await _ingest(ingest_db, COMPLETE_FILE, "complete.log")

        expired = await expire_missions(ingest_db, now=EXPIRY + timedelta(days=365))
        await ingest_db.commit()

        assert expired == []
        mission = (await ingest_db.execute(select(Mission))).scalars().one()
        assert mission.state is MissionState.completed

    async def test_no_timestamps_means_no_defensible_expiry(
        self, ingest_db: AsyncSession
    ) -> None:
        """A mission with neither expiry nor accept time stays accepted."""
        cmdr = Cmdr(fid="F9")
        ingest_db.add(cmdr)
        await ingest_db.flush()
        ingest_db.add(
            Mission(
                cmdr_id=cmdr.id,
                mission_id=1,
                state=MissionState.accepted,
                origin_unknown=True,
            )
        )
        await ingest_db.commit()

        expired = await expire_missions(ingest_db, now=datetime.now(UTC))
        assert expired == []


class TestEffectsAttributedToCompletionTick:
    """FR-ATR-03: the effect lands in the tick containing the *completion*."""

    async def test_effects_bucket_by_completion_not_acceptance(
        self, ingest_db: AsyncSession
    ) -> None:
        await make_squadron(ingest_db, monitors={SYSTEM})

        # One tick around the acceptance, another around the completion.
        accept_tick = Tick(
            window_start=ACCEPTED_AT - timedelta(hours=1),
            window_end=ACCEPTED_AT + timedelta(hours=1),
            source=TickSource.inferred,
            confidence=0.6,
        )
        complete_tick = Tick(
            window_start=COMPLETED_AT - timedelta(hours=1),
            window_end=COMPLETED_AT + timedelta(hours=1),
            source=TickSource.inferred,
            confidence=0.6,
        )
        ingest_db.add_all([accept_tick, complete_tick])
        await ingest_db.commit()

        await _ingest(ingest_db, ACCEPT_FILE, "accept.log")
        await _ingest(ingest_db, COMPLETE_FILE, "complete.log")
        await resolver.reconcile(ingest_db)
        await ingest_db.commit()

        effects = (await ingest_db.execute(select(MissionEffect))).scalars().all()
        assert effects
        for effect in effects:
            assert effect.tick_id == complete_tick.id, (
                "an effect must not be attributed to the tick the mission was "
                "accepted in, which may be weeks earlier"
            )


class TestActivityMapping:
    """FR-ATR-01 and 04-DATA-MODEL.md's event mapping."""

    async def test_a_completion_produces_an_activity_row(
        self, ingest_db: AsyncSession
    ) -> None:
        await make_squadron(ingest_db, monitors={SYSTEM})
        await _ingest(ingest_db, ACCEPT_FILE, "accept.log")
        await _ingest(ingest_db, COMPLETE_FILE, "complete.log")

        rows = (
            await ingest_db.execute(
                select(Activity).where(
                    Activity.activity_type == ActivityType.mission_completed
                )
            )
        ).scalars().all()
        assert len(rows) == 1
        assert rows[0].mission_row_id is not None

    async def test_a_redeemed_voucher_credits_the_station_faction(
        self, ingest_db: AsyncSession
    ) -> None:
        """`D-21`: the beneficiary is where it was cashed in, not who issued it."""
        await make_squadron(ingest_db, monitors={SYSTEM})

        voucher = {
            "timestamp": "2026-03-04T18:30:00Z",
            "event": "RedeemVoucher",
            "Type": "bounty",
            "Amount": 250000,
            # The issuing faction, which is *not* the beneficiary.
            "Factions": [{"Faction": "Issuing Faction", "Amount": 250000}],
        }
        await _ingest(
            ingest_db,
            _file([_position("2026-03-04T18:00:00Z"), voucher], part=3),
            "voucher.log",
        )

        station = await ingest_db.get(Station, MARKET)
        assert station is not None and station.controlling_faction_id is not None

        row = (
            await ingest_db.execute(
                select(Activity).where(
                    Activity.activity_type == ActivityType.bounty_redeemed
                )
            )
        ).scalars().one()

        assert row.beneficiary_faction_id == station.controlling_faction_id
        assert row.details is not None
        assert row.details["issuing_factions"] == ["Issuing Faction"]

        issuer = (
            await ingest_db.execute(
                select(Faction.id).where(Faction.name == "Issuing Faction")
            )
        ).scalar_one_or_none()
        if issuer is not None:
            assert row.beneficiary_faction_id != issuer

    async def test_a_bounty_names_both_beneficiary_and_victim(
        self, ingest_db: AsyncSession
    ) -> None:
        await make_squadron(ingest_db, monitors={SYSTEM})
        bounty = {
            "timestamp": "2026-03-04T18:30:00Z",
            "event": "Bounty",
            "Rewards": [{"Faction": "Paying Faction", "Reward": 12345}],
            "VictimFaction": "Victim Faction",
            "TotalReward": 12345,
        }
        await _ingest(
            ingest_db,
            _file([_position("2026-03-04T18:00:00Z"), bounty], part=4),
            "bounty.log",
        )

        row = (
            await ingest_db.execute(
                select(Activity).where(
                    Activity.activity_type == ActivityType.bounty_issued
                )
            )
        ).scalars().one()
        assert row.beneficiary_faction_id is not None
        assert row.harmed_faction_id is not None
        assert row.beneficiary_faction_id != row.harmed_faction_id
        assert float(row.magnitude) == 12345.0

    async def test_market_sell_magnitude_is_profit_not_gross(
        self, ingest_db: AsyncSession
    ) -> None:
        """04-DATA-MODEL.md: "magnitude = profit (`TotalSale - Count*AvgPricePaid`)"."""
        await make_squadron(ingest_db, monitors={SYSTEM})
        sale = {
            "timestamp": "2026-03-04T18:30:00Z",
            "event": "MarketSell",
            "Type": "$gold_name;",
            "Count": 100,
            "SellPrice": 9000,
            "TotalSale": 900000,
            "AvgPricePaid": 5000,
        }
        await _ingest(
            ingest_db,
            _file([_position("2026-03-04T18:00:00Z"), sale], part=5),
            "sale.log",
        )

        row = (
            await ingest_db.execute(
                select(Activity).where(Activity.activity_type == ActivityType.trade_sell)
            )
        ).scalars().one()
        # 900,000 - 100 * 5,000 = 400,000 profit, not 900,000 revenue.
        assert float(row.magnitude) == 400000.0

    async def test_activity_starts_unassigned_to_any_tick(
        self, ingest_db: AsyncSession
    ) -> None:
        """A tick detected later must be able to claim rows written before it."""
        await make_squadron(ingest_db, monitors={SYSTEM})
        await _ingest(ingest_db, COMPLETE_FILE, "complete.log")

        rows = (await ingest_db.execute(select(Activity))).scalars().all()
        assert rows
        assert all(row.tick_id is None for row in rows)


class TestMonitoringStillApplies:
    """Missions in unmonitored systems are not stored (`FR-ING-10`)."""

    async def test_nothing_is_derived_for_an_unmonitored_system(
        self, ingest_db: AsyncSession
    ) -> None:
        await make_squadron(ingest_db, monitors=set())
        await _ingest(ingest_db, ACCEPT_FILE, "accept.log")
        await _ingest(ingest_db, COMPLETE_FILE, "complete.log")

        assert (
            await ingest_db.execute(select(func.count()).select_from(Mission))
        ).scalar_one() == 0
        assert (
            await ingest_db.execute(select(func.count()).select_from(Activity))
        ).scalar_one() == 0
        # And the monitoring row itself is untouched.
        assert (
            await ingest_db.execute(select(func.count()).select_from(MonitoredSystem))
        ).scalar_one() == 0
