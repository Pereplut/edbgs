"""The ZeroMQ connection to the EDDN relay.

Implements the connection half of the `eddn` process described in
03-ARCHITECTURE.md: "one asyncio loop: connect, decompress, validate,
filter, write observations. Reconnects with backoff; a stalled connection
(no message for `EDDN_STALL_SECONDS`, default 300) is torn down and
re-established."

Two failure modes matter and they are different. A **disconnect** is loud:
the socket errors and reconnection is obvious. A **stall** is silent: the
socket stays open, ZeroMQ reports nothing wrong, and no message ever
arrives. The second is the one that produces "silent staleness (EDDN
reconnecting into nothing)" in the failure table, so the receive has a
timeout and a quiet socket is treated as a broken one.

Memory is flat by construction (06-PLAN.md Phase 4: "The subscriber's memory
is flat over 24 h under full relay load"): frames are processed one at a
time and never accumulated, the socket has a bounded receive high-water
mark so a slow consumer drops rather than queues, and nothing here keeps a
per-message structure.
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import zmq
import zmq.asyncio

logger = logging.getLogger(__name__)

DEFAULT_RELAY_URL = "tcp://eddn.edcd.io:9500"

# Bounded, so a slow database makes ZeroMQ drop messages at the socket
# rather than growing a queue in this process until it is killed. Dropping
# is the right trade: EDDN is a firehose of other people's data, and losing
# some of it costs far less than losing the subscriber.
RECEIVE_HIGH_WATER_MARK = 1000


class RelayStalled(Exception):
    """The socket is open but nothing has arrived for too long."""


@asynccontextmanager
async def relay_socket(
    url: str, *, receive_timeout_seconds: float
) -> AsyncIterator[zmq.asyncio.Socket]:
    """Open a SUB socket on `url`, and close it however the block exits.

    A context manager because the failure path is the important one: a
    reconnect loop that leaks a socket per attempt survives its first
    outage and dies in the second.
    """
    context = zmq.asyncio.Context.instance()
    socket = context.socket(zmq.SUB)
    try:
        socket.setsockopt(zmq.SUBSCRIBE, b"")
        socket.setsockopt(zmq.RCVHWM, RECEIVE_HIGH_WATER_MARK)
        socket.setsockopt(zmq.RCVTIMEO, int(receive_timeout_seconds * 1000))
        # Do not wait on close for messages nobody will read.
        socket.setsockopt(zmq.LINGER, 0)
        socket.connect(url)
        yield socket
    finally:
        socket.close(linger=0)


async def receive_frames(
    socket: zmq.asyncio.Socket, *, stall_seconds: float
) -> AsyncIterator[bytes]:
    """Yield raw frames, raising `RelayStalled` when the relay goes quiet.

    The timeout is what makes a stall detectable at all: without it a socket
    that has silently stopped delivering simply blocks forever, and the
    process looks healthy while ingesting nothing.
    """
    while True:
        try:
            frame = await asyncio.wait_for(socket.recv(), timeout=stall_seconds)
        except TimeoutError as exc:
            raise RelayStalled(
                f"no message from the relay in {stall_seconds:.0f}s"
            ) from exc
        except zmq.ZMQError as exc:
            raise RelayStalled(f"relay socket error: {exc}") from exc
        yield frame


def backoff_delay(attempt: int, *, cap_seconds: float = 60.0) -> float:
    """Exponential backoff with jitter, capped.

    Jittered because every subscriber of a public relay reconnects at the
    same moment after an outage, and synchronised retries turn a recovery
    into a second outage.

    The cap is applied **after** the jitter, not before. Capping the base
    first lets the multiplier carry the result up to 1.5x the cap, which
    makes "capped at 60 s" a sentence that is not true.
    """
    base = 2.0 ** min(attempt, 6)
    jittered = base * (0.5 + random.random())  # noqa: S311 - jitter, not a secret
    return min(cap_seconds, jittered)
