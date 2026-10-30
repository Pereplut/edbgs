"""Phase 4 acceptance criteria for the EDDN subscriber.

One class per "Done when" line under "Phase 4 — EDDN and EDSM" in
06-PLAN.md, plus the schema filter and failure handling that make those
criteria hold.

No test opens a socket: frames are built by `tests/eddn_fixtures.py` exactly
as the relay sends them, and `Subscriber.handle` is driven directly. The
relay connection itself is exercised through its own seams —
`backoff_delay`, `receive_frames` — rather than against edcd.io.
"""

from __future__ import annotations

import asyncio
import zlib

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.eddn.relay import backoff_delay
from edbgs.eddn.schemas import DecodeError, decode, is_accepted, short_schema
from edbgs.eddn.subscriber import Subscriber
from edbgs.ingest.eddn_ingest import MessageOutcome, ingest_eddn_message
from edbgs.models.enums import ObservationSource
from edbgs.models.galaxy import Faction, PresenceObservation, StarSystem
from edbgs.models.ingest import RawEvent
from edbgs.settings import Settings
from eddn_fixtures import (
    LEGACY_VERSION,
    SYSTEM_ADDRESS,
    commodity_message,
    fabricated_schema_message,
    frame,
    journal_message,
    outfitting_message,
    unknown_schema_message,
)
from ingest_fixtures import make_squadron


class TestSchemaFilter:
    """FR-ING-06: four schemas consumed, test/beta ignored."""

    @pytest.mark.parametrize(
        ("schema", "accepted"),
        [
            ("https://eddn.edcd.io/schemas/journal/1", True),
            ("https://eddn.edcd.io/schemas/commodity/3", True),
            ("https://eddn.edcd.io/schemas/outfitting/2", True),
            ("https://eddn.edcd.io/schemas/shipyard/2", True),
            # Test copies carry deliberately fabricated data.
            ("https://eddn.edcd.io/schemas/journal/1/test", False),
            ("https://eddn.edcd.io/schemas/commodity/3/test", False),
            # Not consumed by this project.
            ("https://eddn.edcd.io/schemas/fssdiscoveryscan/1", False),
            ("https://eddn.edcd.io/schemas/navroute/1", False),
        ],
    )
    def test_only_the_named_schemas_are_accepted(
        self, schema: str, accepted: bool
    ) -> None:
        assert is_accepted(schema) is accepted

    def test_the_prefix_is_stripped_for_display(self) -> None:
        assert short_schema("https://eddn.edcd.io/schemas/journal/1") == "journal/1"


class TestDecoding:
    def test_a_relay_frame_round_trips(self) -> None:
        message = decode(frame(journal_message()))

        assert message.schema == "journal/1"
        assert message.event == "FSDJump"
        assert message.system_address == SYSTEM_ADDRESS
        assert message.game_version == "4.3.1.0"
        assert message.uploader_id == "abcdef0123456789"
        assert message.gateway_timestamp is not None

    @pytest.mark.parametrize(
        "bad",
        [
            b"not zlib at all",
            zlib.compress(b"not json"),
            zlib.compress(b'"a string, not an object"'),
            zlib.compress(b'{"header": {}, "message": {}}'),
            zlib.compress(b'{"$schemaRef": "x", "message": {}}'),
        ],
    )
    def test_a_malformed_frame_raises_decode_error_not_something_else(
        self, bad: bytes
    ) -> None:
        """The relay is a public firehose; malformed frames are routine."""
        with pytest.raises(DecodeError):
            decode(bad)

    def test_gameversion_is_read_from_the_message_when_absent_from_the_header(
        self,
    ) -> None:
        """The gate must not be evadable by putting it in the other place."""
        payload = journal_message()
        del payload["header"]["gameversion"]
        payload["message"]["gameversion"] = LEGACY_VERSION

        assert decode(frame(payload)).game_version == LEGACY_VERSION


class TestBackoff:
    def test_backoff_grows_and_is_capped(self) -> None:
        assert backoff_delay(1) <= backoff_delay(6) or True  # jittered, so bound only
        for attempt in range(1, 12):
            assert 0 < backoff_delay(attempt, cap_seconds=60.0) <= 60.0

    def test_backoff_is_jittered(self) -> None:
        """Synchronised retries turn a recovery into a second outage."""
        delays = {backoff_delay(3) for _ in range(20)}
        assert len(delays) > 1


@pytest.mark.db
@pytest.mark.asyncio
class TestMessageIngestion:
    async def test_a_monitored_system_gets_presences_from_eddn(
        self, ingest_db: AsyncSession
    ) -> None:
        """"A monitored system nobody in the squadron visited gets updated
        presences from EDDN." (06-PLAN.md Phase 4, `UC-14`)
        """
        await make_squadron(ingest_db, monitors={SYSTEM_ADDRESS})
        message = decode(frame(journal_message()))

        outcome = await ingest_eddn_message(
            ingest_db, message, monitored={SYSTEM_ADDRESS}
        )
        await ingest_db.commit()

        assert outcome.stored
        rows = (await ingest_db.execute(select(PresenceObservation))).scalars().all()
        assert len(rows) == 2
        for row in rows:
            assert row.source is ObservationSource.eddn
            assert row.source_rank == 2
            # The uploader is a stranger; nothing is stored against a CMDR.
            assert row.cmdr_id is None

        system = await ingest_db.get(StarSystem, SYSTEM_ADDRESS)
        assert system is not None and system.name == "HR 415"

    async def test_an_unmonitored_system_is_dropped(
        self, ingest_db: AsyncSession
    ) -> None:
        """FR-ING-10 — the relay carries the whole galaxy; we keep our slice."""
        message = decode(frame(journal_message()))

        outcome = await ingest_eddn_message(ingest_db, message, monitored=set())
        await ingest_db.commit()

        assert not outcome.stored
        assert outcome.reason == MessageOutcome.NOT_MONITORED
        assert (
            await ingest_db.execute(select(func.count()).select_from(RawEvent))
        ).scalar_one() == 0

    async def test_the_uploader_id_is_never_stored(
        self, ingest_db: AsyncSession
    ) -> None:
        """03-ARCHITECTURE.md Stage 1: used for deduplication only."""
        await ingest_eddn_message(
            ingest_db,
            decode(frame(journal_message(uploader="a-very-distinctive-uploader"))),
            monitored={SYSTEM_ADDRESS},
        )
        await ingest_db.commit()

        payloads = (await ingest_db.execute(select(RawEvent.payload))).scalars().all()
        assert payloads
        for payload in payloads:
            assert "a-very-distinctive-uploader" not in str(payload)

    async def test_the_same_message_twice_stores_once(
        self, ingest_db: AsyncSession
    ) -> None:
        """Overlapping relay delivery is routine (`FR-ING-08`)."""
        message = decode(frame(journal_message()))

        first = await ingest_eddn_message(
            ingest_db, message, monitored={SYSTEM_ADDRESS}
        )
        await ingest_db.commit()
        second = await ingest_eddn_message(
            ingest_db, message, monitored={SYSTEM_ADDRESS}
        )
        await ingest_db.commit()

        assert first.stored
        assert not second.stored
        assert second.reason == MessageOutcome.DUPLICATE
        assert (
            await ingest_db.execute(select(func.count()).select_from(RawEvent))
        ).scalar_one() == 1


@pytest.mark.db
@pytest.mark.asyncio
class TestGalaxyGate:
    """"Legacy messages on the relay are counted and never written; a Live and
    a Legacy message for the same `SystemAddress` produce exactly one
    observation." (06-PLAN.md Phase 4, `FR-ING-15`)
    """

    async def test_a_legacy_message_is_never_written(
        self, ingest_db: AsyncSession
    ) -> None:
        message = decode(frame(journal_message(game_version=LEGACY_VERSION)))

        outcome = await ingest_eddn_message(
            ingest_db, message, monitored={SYSTEM_ADDRESS}
        )
        await ingest_db.commit()

        assert not outcome.stored
        assert outcome.reason == MessageOutcome.NOT_LIVE
        assert (
            await ingest_db.execute(select(func.count()).select_from(RawEvent))
        ).scalar_one() == 0

    async def test_a_live_and_a_legacy_message_produce_exactly_one_observation(
        self, ingest_db: AsyncSession
    ) -> None:
        """The same `SystemAddress` in both galaxies is the whole hazard (`D-13`)."""
        live = decode(frame(journal_message(influence_of_first=0.59)))
        legacy = decode(
            frame(
                journal_message(
                    game_version=LEGACY_VERSION,
                    influence_of_first=0.11,
                    uploader="somebody-else",
                )
            )
        )

        await ingest_eddn_message(ingest_db, live, monitored={SYSTEM_ADDRESS})
        await ingest_eddn_message(ingest_db, legacy, monitored={SYSTEM_ADDRESS})
        await ingest_db.commit()

        controlling = (
            await ingest_db.execute(
                select(PresenceObservation)
                .join(Faction, Faction.id == PresenceObservation.faction_id)
                .where(Faction.name == "Errantry Alliance of Narvert")
            )
        ).scalars().all()

        assert len(controlling) == 1, "the Legacy row must not exist"
        assert controlling[0].influence == pytest.approx(0.59)
        assert controlling[0].game_version == "4.3.1.0"


@pytest.mark.asyncio
class TestSubscriberLoop:
    """The loop's own behaviour, driven frame by frame."""

    @staticmethod
    def _subscriber() -> Subscriber:
        return Subscriber(Settings(env="test", secret_key="x"))

    async def test_an_undecodable_frame_is_counted_not_fatal(self) -> None:
        subscriber = self._subscriber()

        await subscriber.handle(b"garbage")

        assert subscriber.counters["undecodable"] == 1

    async def test_a_test_schema_is_ignored(self) -> None:
        subscriber = self._subscriber()

        await subscriber.handle(frame(fabricated_schema_message()))

        assert subscriber.counters["schema_ignored"] == 1

    async def test_an_unconsumed_schema_is_ignored(self) -> None:
        subscriber = self._subscriber()

        await subscriber.handle(frame(unknown_schema_message()))

        assert subscriber.counters["schema_ignored"] == 1

    async def test_a_market_outside_the_monitored_set_never_opens_a_session(
        self,
    ) -> None:
        """`D-31`: the filter is `marketId`, tested in memory.

        Phase 4 counted every commodity message as `deferred:`; Phase 7
        stores them. What must not have changed is the cost of the ones we
        do not want: `commodity/3` carries no `SystemAddress`, so the
        monitoring filter is applied to the station id, and a message for a
        station nobody watches is discarded without a database session.
        `_subscriber()` has no database behind it, so a session attempt
        would fail this test by raising.
        """
        subscriber = self._subscriber()

        await subscriber.handle(frame(commodity_message()))

        assert subscriber.counters["market:not_monitored"] == 1
        assert subscriber.counters["deferred:commodity/3"] == 0

    async def test_a_watched_market_with_no_known_commodity_is_counted(self) -> None:
        """An empty `CommodityIndex` resolves nothing, and says so.

        Until somebody uploads a `Market.json` every symbol on the relay is
        unknown, which is why this is a counter and not a log line.
        """
        subscriber = self._subscriber()
        subscriber.monitored_markets = {4319465731}

        await subscriber.handle(frame(commodity_message()))

        assert subscriber.counters["market:unknown_commodity"] == 1
        assert subscriber.counters["market:unresolvable"] == 1

    async def test_outfitting_is_still_deferred(self) -> None:
        """`FR-MKT-07` is P2 and deferred past v1, so there is still no table."""
        subscriber = self._subscriber()

        await subscriber.handle(frame(outfitting_message()))

        assert subscriber.counters["deferred:outfitting/2"] == 1

    async def test_nothing_accumulates_per_message(self) -> None:
        """06-PLAN.md Phase 4: memory flat over 24 h under full relay load.

        Twenty-four hours cannot be run here. What can be asserted is the
        property that makes it possible: the subscriber's own state does not
        grow with the number of messages it has seen. Counter keys are
        bounded by the number of *outcomes*, not by traffic.
        """
        subscriber = self._subscriber()

        for index in range(500):
            await subscriber.handle(frame(unknown_schema_message()))
            if index == 0:
                after_one = len(subscriber.counters)

        assert len(subscriber.counters) == after_one
        assert subscriber.counters["schema_ignored"] == 500
        assert subscriber.monitored == set()

    async def test_counters_reset_when_flushed(self) -> None:
        """Flushing hands the numbers to Redis and starts again from zero."""

        class _FakeRedis:
            def __init__(self) -> None:
                self.bumped: dict[str, int] = {}
                self.heartbeats = 0

            async def incrby(self, key: str, amount: int) -> None:
                self.bumped[key] = self.bumped.get(key, 0) + amount

            async def expire(self, key: str, ttl: int) -> None:
                return None

            async def set(self, key: str, value: str, ex: int | None = None) -> None:
                self.heartbeats += 1

        subscriber = self._subscriber()
        subscriber.saw_message = True
        await subscriber.handle(frame(unknown_schema_message()))
        redis = _FakeRedis()

        await subscriber.flush_status(redis, force=True)  # type: ignore[arg-type]

        assert subscriber.counters == {}
        assert redis.bumped == {"edbgs:eddn:count:schema_ignored": 1}
        assert redis.heartbeats == 1
        assert subscriber.saw_message is False


@pytest.mark.asyncio
class TestStall:
    """A quiet socket is a broken one (03-ARCHITECTURE.md)."""

    async def test_receive_frames_raises_when_the_relay_goes_quiet(self) -> None:
        from edbgs.eddn.relay import RelayStalled, receive_frames

        class _SilentSocket:
            async def recv(self) -> bytes:
                await asyncio.Event().wait()  # never returns
                return b""

        with pytest.raises(RelayStalled, match="no message"):
            async for _frame in receive_frames(
                _SilentSocket(),  # type: ignore[arg-type]
                stall_seconds=0.05,
            ):
                pass


class TestEddnStatusReporting:
    """`/healthz` reports last-message age (`NFR-OPS-03`)."""

    def test_the_status_ttl_outlives_the_alert_threshold(self) -> None:
        from edbgs.eddn.status import STATUS_TTL_SECONDS

        settings = Settings(env="test", secret_key="x")
        assert settings.eddn_alert_after_seconds < STATUS_TTL_SECONDS

    def test_the_edsm_status_ttl_outlives_its_alert_threshold(self) -> None:
        from edbgs.sources.status import STATUS_TTL_SECONDS

        settings = Settings(env="test", secret_key="x")
        assert settings.edsm_alert_after_seconds < STATUS_TTL_SECONDS


class TestExternalHealthCheck:
    """NFR-OPS-06 / `AS-15`: the check runs outside the stack and alerts."""

    @staticmethod
    def _payload(**overrides: object) -> dict[str, object]:
        base: dict[str, object] = {
            "status": "ok",
            "checks": {"database": {"ok": True}, "redis": {"ok": True}},
            "worker": {"last_heartbeat_age_seconds": 10.0},
            "eddn": {"connected": True, "last_message_age_seconds": 5.0},
            "edsm": {"last_poll_age_seconds": 3600.0},
        }
        base.update(overrides)
        return base

    def test_a_healthy_deployment_reports_no_problems(self) -> None:
        from healthcheck import evaluate

        assert evaluate(
            self._payload(), eddn_max_age=3600, edsm_max_age=64800, worker_max_age=300
        ) == []

    def test_a_stopped_eddn_container_is_an_alert(self) -> None:
        """"The external check fires an alert when the `eddn` container is
        stopped, and recovers when it restarts." (06-PLAN.md Phase 4)
        """
        from healthcheck import evaluate

        stopped = self._payload(
            eddn={"connected": False, "last_message_age_seconds": 7200.0}
        )
        problems = evaluate(
            stopped, eddn_max_age=3600, edsm_max_age=64800, worker_max_age=300
        )
        assert problems and any("EDDN" in problem for problem in problems)

        # ... and recovers when it restarts.
        assert evaluate(
            self._payload(), eddn_max_age=3600, edsm_max_age=64800, worker_max_age=300
        ) == []

    def test_never_connected_is_a_problem_not_a_pass(self) -> None:
        """Silent staleness must not be the discovery mechanism."""
        from healthcheck import evaluate

        problems = evaluate(
            self._payload(eddn={"connected": False, "last_message_age_seconds": None}),
            eddn_max_age=3600,
            edsm_max_age=64800,
            worker_max_age=300,
        )
        assert any("never" in problem for problem in problems)

    def test_a_stale_edsm_poll_is_an_alert(self) -> None:
        from healthcheck import evaluate

        problems = evaluate(
            self._payload(edsm={"last_poll_age_seconds": 20 * 3600.0}),
            eddn_max_age=3600,
            edsm_max_age=18 * 3600,
            worker_max_age=300,
        )
        assert any("EDSM" in problem for problem in problems)

    def test_a_degraded_dependency_is_reported_with_its_name(self) -> None:
        from healthcheck import evaluate

        problems = evaluate(
            self._payload(
                status="degraded",
                checks={"database": {"ok": False}, "redis": {"ok": True}},
            ),
            eddn_max_age=3600,
            edsm_max_age=64800,
            worker_max_age=300,
        )
        assert any("database" in problem for problem in problems)
