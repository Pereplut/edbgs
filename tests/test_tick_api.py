"""The community tick API client, and what a tick from it does to our own.

`OQ-02` is answered — EDCD's detector at <https://tick.edcd.io/> — so this
covers the half of `FR-BGS-07` Phase 5 left as a documented seam, per
`D-35`.

**The fixtures are the live contract, verified not assumed.** The bodies
below were taken from the running service on 2026-10-30, including the
shape that would have broken a client written from a guess: `/api/tick`
returns a **bare JSON string**, not an object. `D-26`'s whole argument for
leaving this unimplemented was that a plausible-but-wrong endpoint writes
confident, wrong boundaries into influence history, so the one thing these
tests must not do is restate an invented shape.

The range fixture is also real, and carries the case a daily assumption
would get wrong: 2026-10-26 has **two** ticks.

No network: every call goes through an injected `httpx.MockTransport`.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.bgs import ticks
from edbgs.models.bgs import Tick
from edbgs.models.enums import TickSource
from edbgs.sources.tick_api import (
    LATEST_ENDPOINT,
    RANGE_ENDPOINT,
    TickApiClient,
    TickApiFailure,
    parse_timestamp,
)

# Verbatim from the live service, 2026-10-30.
LATEST_BODY = '"2026-10-30T16:58:04+00:00"'
RANGE_BODY = (
    '[{"TIME": "2026-10-26T09:11:45+00:00"}, '
    '{"TIME": "2026-10-26T16:11:05+00:00"}, '
    '{"TIME": "2026-10-27T16:57:46+00:00"}]'
)

LATEST = datetime(2026, 10, 30, 16, 58, 4, tzinfo=UTC)
RANGE = [
    datetime(2026, 10, 26, 9, 11, 45, tzinfo=UTC),
    datetime(2026, 10, 26, 16, 11, 5, tzinfo=UTC),
    datetime(2026, 10, 27, 16, 57, 46, tzinfo=UTC),
]


def client_returning(
    *, latest: str | None = None, ranged: str | None = None, status: int = 200
) -> TickApiClient:
    """A client wired to canned bodies, with no retry delay worth waiting on."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == LATEST_ENDPOINT:
            return httpx.Response(status, content=latest or LATEST_BODY)
        if request.url.path == RANGE_ENDPOINT:
            return httpx.Response(status, content=ranged or RANGE_BODY)
        return httpx.Response(404, content=b"not found")

    return TickApiClient(
        transport=httpx.MockTransport(handler), max_attempts=1, timeout_seconds=1.0
    )


def failing_client(exception: Exception) -> TickApiClient:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exception

    return TickApiClient(
        transport=httpx.MockTransport(handler), max_attempts=1, timeout_seconds=1.0
    )


class TestParseTimestamp:
    def test_it_reads_the_services_offset_format(self) -> None:
        assert parse_timestamp("2026-10-30T16:58:04+00:00") == LATEST

    def test_it_normalises_a_non_utc_offset(self) -> None:
        """Domain rule 2: everything stored is timezone-aware UTC."""
        parsed = parse_timestamp("2026-10-30T18:58:04+02:00")

        assert parsed == LATEST
        assert parsed is not None and parsed.tzinfo is UTC

    def test_a_naive_timestamp_is_read_as_utc(self) -> None:
        """The service documents UTC; a missing offset must not go in naive."""
        parsed = parse_timestamp("2026-10-30T16:58:04")

        assert parsed == LATEST
        assert parsed is not None and parsed.tzinfo is not None

    @pytest.mark.parametrize(
        "raw", ["", "   ", "not a timestamp", None, 17, {"TIME": "x"}, []]
    )
    def test_anything_that_is_not_a_timestamp_is_none(self, raw: object) -> None:
        assert parse_timestamp(raw) is None


class TestLatestTick:
    async def test_it_reads_a_bare_json_string(self) -> None:
        """The shape a guessed client would have got wrong."""
        result = await client_returning().latest_tick()

        assert result == LATEST

    async def test_an_object_is_a_contract_change_not_an_absence(self) -> None:
        """Reading `{}` as "no tick yet" is the quiet failure to avoid."""
        result = await client_returning(latest='{"time": "2026-10-30T16:58:04Z"}').latest_tick()

        assert isinstance(result, TickApiFailure)
        assert result.retryable is False

    async def test_a_timeout_is_a_typed_retryable_failure(self) -> None:
        result = await failing_client(httpx.ConnectTimeout("too slow")).latest_tick()

        assert isinstance(result, TickApiFailure)
        assert result.retryable is True
        # Falsy, so it can never be mistaken for a tick.
        assert not result

    async def test_a_500_is_retryable_and_a_404_is_not(self) -> None:
        server_error = await client_returning(status=503).latest_tick()
        client_error = await client_returning(status=404).latest_tick()

        assert isinstance(server_error, TickApiFailure) and server_error.retryable
        assert isinstance(client_error, TickApiFailure)
        assert client_error.retryable is False

    async def test_a_200_that_is_not_json_is_refused(self) -> None:
        result = await client_returning(latest="<html>maintenance</html>").latest_tick()

        assert isinstance(result, TickApiFailure)
        assert result.retryable is False


class TestTicksBetween:
    async def test_it_reads_the_range_shape(self) -> None:
        result = await client_returning().ticks_between(
            date(2026, 10, 25), date(2026, 10, 27)
        )

        assert result == RANGE

    async def test_two_ticks_in_one_day_are_both_kept(self) -> None:
        """2026-10-26 really does carry two. Nothing here assumes daily."""
        result = await client_returning().ticks_between(
            date(2026, 10, 26), date(2026, 10, 26)
        )

        assert isinstance(result, list)
        same_day = [moment for moment in result if moment.date() == date(2026, 10, 26)]
        assert len(same_day) == 2

    async def test_it_sends_inclusive_iso_dates(self) -> None:
        seen: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen.update(dict(request.url.params))
            return httpx.Response(200, content=RANGE_BODY)

        client = TickApiClient(transport=httpx.MockTransport(handler), max_attempts=1)
        await client.ticks_between(date(2026, 10, 25), date(2026, 10, 27))

        assert seen == {"start": "2026-10-25", "end": "2026-10-27"}

    async def test_one_bad_entry_does_not_lose_the_others(self) -> None:
        body = json.dumps(
            [
                {"TIME": "2026-10-26T09:11:45+00:00"},
                {"TIME": "yesterday"},
                {"NOPE": "2026-10-27T16:57:46+00:00"},
                {"TIME": "2026-10-27T16:57:46+00:00"},
            ]
        )
        result = await client_returning(ranged=body).ticks_between(
            date(2026, 10, 26), date(2026, 10, 27)
        )

        assert result == [RANGE[0], RANGE[2]]

    async def test_a_backwards_range_is_refused_without_a_request(self) -> None:
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(200, content=RANGE_BODY)

        client = TickApiClient(transport=httpx.MockTransport(handler), max_attempts=1)
        result = await client.ticks_between(date(2026, 10, 27), date(2026, 10, 25))

        assert isinstance(result, TickApiFailure)
        assert result.retryable is False
        assert calls == []

    async def test_an_object_where_a_list_belongs_is_refused(self) -> None:
        client = client_returning(ranged='{"TIME": "2026-10-26T09:11:45+00:00"}')
        result = await client.ticks_between(date(2026, 10, 26), date(2026, 10, 26))

        assert isinstance(result, TickApiFailure)


@pytest.mark.db
class TestConfirmOrRecord:
    """What an API timestamp does to the ticks we already hold."""

    async def test_it_confirms_an_inferred_tick_it_falls_inside(
        self, ingest_db: AsyncSession
    ) -> None:
        inferred = Tick(
            window_start=LATEST - timedelta(hours=2),
            window_end=LATEST + timedelta(hours=2),
            source=TickSource.inferred,
            confidence=ticks.INFERRED_CONFIDENCE,
            systems_agreeing=3,
        )
        ingest_db.add(inferred)
        await ingest_db.flush()

        tick, created = await ticks.confirm_or_record(ingest_db, LATEST)

        assert created is False
        assert tick is not None and tick.id == inferred.id
        assert tick.source is TickSource.api_confirmed
        assert float(tick.confidence) == pytest.approx(ticks.API_CONFIRMED_CONFIDENCE)
        # The precise instant is recorded without rewriting the window.
        assert tick.detected_at == LATEST
        assert tick.window_start == inferred.window_start
        assert tick.window_end == inferred.window_end
        assert tick.systems_agreeing == 3

    async def test_it_records_a_tick_we_could_not_have_inferred(
        self, ingest_db: AsyncSession
    ) -> None:
        """The API is a detection signal, not only a confirmation one."""
        tick, created = await ticks.confirm_or_record(ingest_db, LATEST)

        assert created is True
        assert tick is not None
        assert tick.source is TickSource.api_confirmed
        assert tick.window_start == LATEST
        assert tick.window_end == LATEST + ticks.API_TICK_WINDOW
        # Nobody agreed on it, because we had nothing either side of it.
        assert tick.systems_agreeing == 0
        assert tick.note is not None and "community tick API" in tick.note

    async def test_a_second_pass_changes_nothing(
        self, ingest_db: AsyncSession
    ) -> None:
        """Polled every ten minutes, so repeating must be free and harmless."""
        first, created_first = await ticks.confirm_or_record(ingest_db, LATEST)
        assert created_first and first is not None
        detected_at = first.detected_at

        second, created_second = await ticks.confirm_or_record(ingest_db, LATEST)

        assert created_second is False
        assert second is not None and second.id == first.id
        assert second.detected_at == detected_at
        assert (
            await ingest_db.execute(select(func.count()).select_from(Tick))
        ).scalar_one() == 1

    async def test_an_already_confirmed_tick_is_left_alone(
        self, ingest_db: AsyncSession
    ) -> None:
        confirmed = Tick(
            window_start=LATEST - timedelta(hours=1),
            window_end=LATEST + timedelta(hours=1),
            source=TickSource.api_confirmed,
            confidence=ticks.API_CONFIRMED_CONFIDENCE,
            systems_agreeing=2,
            detected_at=LATEST,
        )
        ingest_db.add(confirmed)
        await ingest_db.flush()

        assert not await ticks.promote_to_confirmed(
            ingest_db, confirmed, api_timestamp=LATEST + timedelta(minutes=5)
        )
        assert confirmed.detected_at == LATEST

    async def test_a_tick_outside_every_window_is_its_own(
        self, ingest_db: AsyncSession
    ) -> None:
        """Two ticks in one day must not be collapsed into one."""
        earlier, _ = await ticks.confirm_or_record(ingest_db, RANGE[0])
        later, _ = await ticks.confirm_or_record(ingest_db, RANGE[1])

        assert earlier is not None and later is not None
        assert earlier.id != later.id
        assert (
            await ingest_db.execute(select(func.count()).select_from(Tick))
        ).scalar_one() == 2


@pytest.mark.db
class TestFetchApiTick:
    async def test_it_confirms_the_latest_tick(self, ingest_db: AsyncSession) -> None:
        inferred = Tick(
            window_start=LATEST - timedelta(hours=1),
            window_end=LATEST + timedelta(hours=1),
            source=TickSource.inferred,
            confidence=ticks.INFERRED_CONFIDENCE,
            systems_agreeing=2,
        )
        ingest_db.add(inferred)
        await ingest_db.flush()

        tick = await ticks.fetch_api_tick(ingest_db, client_returning())

        assert tick is not None
        assert tick.source is TickSource.api_confirmed

    async def test_an_unavailable_api_leaves_inferred_ticks_untouched(
        self, ingest_db: AsyncSession
    ) -> None:
        """A tick API that is down must not be able to unconfirm history."""
        inferred = Tick(
            window_start=LATEST - timedelta(hours=1),
            window_end=LATEST + timedelta(hours=1),
            source=TickSource.inferred,
            confidence=ticks.INFERRED_CONFIDENCE,
            systems_agreeing=2,
        )
        ingest_db.add(inferred)
        await ingest_db.flush()

        tick = await ticks.fetch_api_tick(
            ingest_db, failing_client(httpx.ConnectError("refused"))
        )

        assert tick is None
        assert inferred.source is TickSource.inferred
        assert float(inferred.confidence) == pytest.approx(ticks.INFERRED_CONFIDENCE)
        assert (
            await ingest_db.execute(select(func.count()).select_from(Tick))
        ).scalar_one() == 1


@pytest.mark.db
class TestSyncApiTicks:
    """Confirming ticks we inferred *late* (`FR-ING-09`)."""

    async def test_it_confirms_a_tick_the_latest_poll_has_moved_past(
        self, ingest_db: AsyncSession
    ) -> None:
        stale = Tick(
            window_start=RANGE[0] - timedelta(hours=1),
            window_end=RANGE[0] + timedelta(hours=1),
            source=TickSource.inferred,
            confidence=ticks.INFERRED_CONFIDENCE,
            systems_agreeing=2,
        )
        ingest_db.add(stale)
        await ingest_db.flush()

        result = await ticks.sync_api_ticks(
            ingest_db,
            client_returning(),
            since=RANGE[0] - timedelta(days=1),
            until=RANGE[-1],
        )

        assert result.ok
        assert result.fetched == 3
        assert result.confirmed == 1
        # The two the detector never saw are recorded.
        assert result.created == 2
        assert stale.source is TickSource.api_confirmed

    async def test_it_is_idempotent(self, ingest_db: AsyncSession) -> None:
        kwargs = {"since": RANGE[0] - timedelta(days=1), "until": RANGE[-1]}

        first = await ticks.sync_api_ticks(ingest_db, client_returning(), **kwargs)
        second = await ticks.sync_api_ticks(ingest_db, client_returning(), **kwargs)

        assert first.created == 3
        assert second.created == 0
        assert (
            await ingest_db.execute(select(func.count()).select_from(Tick))
        ).scalar_one() == 3

    async def test_a_failure_is_reported_and_writes_nothing(
        self, ingest_db: AsyncSession
    ) -> None:
        result = await ticks.sync_api_ticks(
            ingest_db,
            failing_client(httpx.ReadTimeout("slow")),
            since=RANGE[0] - timedelta(days=1),
        )

        assert not result.ok
        assert result.failure is not None
        assert (
            await ingest_db.execute(select(func.count()).select_from(Tick))
        ).scalar_one() == 0
