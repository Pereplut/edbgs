"""Measure page latency under concurrent load.

Implements the measurement half of `NFR-PERF-01` ("20 concurrent users; p95
page render < 500 ms for a system page with 12 months of history") and Phase
9's "load test at 20 concurrent users".

    python scripts/seed.py --force --scale --systems 200 --months 12
    python scripts/loadtest.py

Three things this is deliberately careful about, because a load test that is
wrong is worse than none - it produces a number people quote.

1. **It measures the application, not the network or a browser.** Requests go
   through `httpx.ASGITransport` straight into the ASGI app in this process,
   so what is timed is routing, queries and rendering. That is what
   `NFR-PERF-01` is about; adding Caddy and TLS would measure the proxy's
   loopback performance too and make the figure depend on the host's TLS
   library.

2. **It warms up first and discards those samples.** The first request per
   worker pays for connection setup and SQLAlchemy's statement compilation,
   which is real but is not what a p95 over a working day looks like.

3. **It reports p50/p95/p99 and the worst case, not a mean.** A mean hides
   exactly the tail the requirement is written about.

The threshold check is this script's exit code rather than a pytest
assertion. A p95 in CI measures the runner's neighbours, and a flaky
performance gate is one people learn to re-run until it passes - which is
worse than not having it. `tests/test_loadtest.py` covers the statistics and
the argument handling, which are the parts that can be wrong deterministically.

Not part of a deployment.
"""

from __future__ import annotations

import argparse
import asyncio
import math
import re
import statistics
import sys
import time
from dataclasses import dataclass, field

import httpx

from edbgs.logging import configure_logging
from edbgs.settings import get_settings

DEFAULT_USERS = 20
DEFAULT_REQUESTS = 20
DEFAULT_WARMUP = 2
# `NFR-PERF-01`: "p95 page render < 500 ms".
P95_BUDGET_MS = 500.0


@dataclass
class Samples:
    """Latencies in milliseconds, and what went wrong."""

    latencies_ms: list[float] = field(default_factory=list)
    statuses: dict[int, int] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    def record(self, *, elapsed_ms: float, status: int) -> None:
        self.latencies_ms.append(elapsed_ms)
        self.statuses[status] = self.statuses.get(status, 0) + 1

    @property
    def ok(self) -> bool:
        """Every sample was a 200 and nothing raised.

        Checked before any percentile is reported: a run where the page 404s
        is fast and meaningless, and a "p95 of 3 ms" from a login redirect is
        the classic way a load test lies.
        """
        return not self.errors and set(self.statuses) == {200}


def percentile(values: list[float], fraction: float) -> float:
    """Nearest-rank percentile: `ceil(fraction * n)`, 1-indexed.

    Written out rather than taken from `statistics.quantiles`, which
    interpolates - so it can report a latency that never happened - and needs
    at least two data points.

    Nearest rank has a consequence worth stating, because it is easy to
    expect otherwise: with 20 samples, p95 is the 19th slowest, so one slow
    request in twenty moves p99 and the maximum but **not** p95. That is the
    definition working correctly, not the tail being hidden; it is also why
    the run defaults to 20 users x 20 requests (400 samples) rather than 20
    requests total.
    """
    if not values:
        raise ValueError("no samples")
    ordered = sorted(values)
    rank = math.ceil(fraction * len(ordered))
    rank = max(1, min(len(ordered), rank))
    return ordered[rank - 1]


def summarise(samples: Samples) -> dict[str, float]:
    values = samples.latencies_ms
    return {
        "n": float(len(values)),
        "min": min(values),
        "p50": percentile(values, 0.50),
        "p95": percentile(values, 0.95),
        "p99": percentile(values, 0.99),
        "max": max(values),
        "mean": statistics.fmean(values),
    }


async def sign_in(client: httpx.AsyncClient, email: str, password: str) -> None:
    """Log in, or raise with the reason.

    Every page under test needs a session, and an unauthenticated run would
    silently measure redirects to `/login` - fast, and nothing to do with the
    requirement.
    """
    page = await client.get("/login")
    match = re.search(r'name="csrf_token" value="([^"]+)"', page.text)
    if match is None:
        raise RuntimeError("no CSRF token on /login; is the app serving?")
    response = await client.post(
        "/login",
        data={"csrf_token": match.group(1), "email": email, "password": password},
    )
    if response.status_code != 303:
        raise RuntimeError(
            f"login failed ({response.status_code}). Seeded? And if the app is "
            "on plain HTTP, EDBGS_SESSION_COOKIE_SECURE=false is required."
        )


async def worker(
    app: object, path: str, *, requests: int, warmup: int, samples: Samples,
    email: str, password: str,
) -> None:
    """One simulated user: its own client, cookie jar and session."""
    transport = httpx.ASGITransport(app=app)  # type: ignore[arg-type]  # ASGI app, not typed as such here
    async with httpx.AsyncClient(
        transport=transport, base_url="http://loadtest", timeout=30.0
    ) as client:
        try:
            await sign_in(client, email, password)
        except Exception as exc:  # noqa: BLE001 - reported, not raised, so one worker cannot abort the run
            samples.errors.append(f"login: {exc}")
            return

        for index in range(warmup + requests):
            started = time.perf_counter()
            try:
                response = await client.get(path)
            except Exception as exc:  # noqa: BLE001 - same reason
                samples.errors.append(f"request: {exc}")
                return
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            if index >= warmup:
                samples.record(elapsed_ms=elapsed_ms, status=response.status_code)


async def run(
    *, path: str, users: int, requests: int, warmup: int, email: str, password: str
) -> Samples:
    from edbgs.main import create_app

    app = create_app()
    samples = Samples()
    await asyncio.gather(
        *(
            worker(
                app,
                path,
                requests=requests,
                warmup=warmup,
                samples=samples,
                email=email,
                password=password,
            )
            for _ in range(users)
        )
    )
    return samples


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="loadtest", description="Measure page latency under load (NFR-PERF-01)."
    )
    parser.add_argument(
        "--path",
        default=None,
        help=(
            "page to hammer. Defaults to the first monitored system's page, "
            "which is what NFR-PERF-01 names."
        ),
    )
    parser.add_argument("--users", type=int, default=DEFAULT_USERS)
    parser.add_argument("--requests", type=int, default=DEFAULT_REQUESTS)
    parser.add_argument("--warmup", type=int, default=DEFAULT_WARMUP)
    parser.add_argument("--email", default="admin@example.test")
    parser.add_argument("--password", default="seed-password-change-me")
    parser.add_argument(
        "--budget-ms",
        type=float,
        default=P95_BUDGET_MS,
        help="p95 budget. Exit 1 when exceeded.",
    )
    args = parser.parse_args(argv)

    configure_logging("WARNING")
    settings = get_settings()

    path = args.path
    if path is None:
        path = await _first_system_path(settings.database_url)
        if path is None:
            print(
                "no monitored systems found. Run:\n"
                "  python scripts/seed.py --force --scale --systems 200 --months 12",
                file=sys.stderr,
            )
            return 2

    print(f"{args.users} concurrent users x {args.requests} requests -> {path}")
    print(f"(discarding {args.warmup} warm-up requests per user)\n")

    started = time.perf_counter()
    samples = await run(
        path=path,
        users=args.users,
        requests=args.requests,
        warmup=args.warmup,
        email=args.email,
        password=args.password,
    )
    wall = time.perf_counter() - started

    for error in samples.errors[:5]:
        print(f"  error: {error}", file=sys.stderr)
    if not samples.latencies_ms:
        print("no samples collected.", file=sys.stderr)
        return 2
    if not samples.ok:
        print(
            f"refusing to report a percentile: statuses={samples.statuses} "
            f"errors={len(samples.errors)}.\n"
            "A run that did not render the page is fast and meaningless.",
            file=sys.stderr,
        )
        return 2

    stats = summarise(samples)
    print(f"  samples   {int(stats['n'])} in {wall:.1f}s")
    print(f"  min       {stats['min']:7.1f} ms")
    print(f"  p50       {stats['p50']:7.1f} ms")
    print(f"  p95       {stats['p95']:7.1f} ms   (budget {args.budget_ms:.0f} ms)")
    print(f"  p99       {stats['p99']:7.1f} ms")
    print(f"  max       {stats['max']:7.1f} ms")
    print(f"  mean      {stats['mean']:7.1f} ms")

    if stats["p95"] > args.budget_ms:
        print(
            f"\nFAIL: p95 {stats['p95']:.1f} ms exceeds the "
            f"{args.budget_ms:.0f} ms budget (NFR-PERF-01).",
            file=sys.stderr,
        )
        return 1
    print(f"\nPASS: p95 within the {args.budget_ms:.0f} ms budget (NFR-PERF-01).")
    return 0


async def _first_system_path(database_url: str) -> str | None:
    from sqlalchemy import select

    from edbgs.models.galaxy import MonitoredSystem
    from edbgs.models.session import session_scope

    async with session_scope(database_url) as session:
        address = (
            await session.execute(
                select(MonitoredSystem.system_address)
                .order_by(MonitoredSystem.system_address)
                .limit(1)
            )
        ).scalars().first()
    return None if address is None else f"/systems/{address}"


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
