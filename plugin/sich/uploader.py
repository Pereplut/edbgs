"""Draining the spool: one batch at a time, with backoff, until told to stop.

Implements `UC-02` step 4 ("the plugin retains unacknowledged batches
locally and retries with backoff; the server's idempotency makes retries
safe") and 3a (a revoked token stops the retrying and says so).

**The loop is a method, not a thread.** `drain_once` does one unit of work
and returns what happened; the thread in `load.py` is a `while` around it.
That is what makes the retry policy testable without sleeping: a test calls
`drain_once` with the clock it chooses and asserts on the state that came
out, rather than waiting five seconds to find out whether the backoff
worked.

**A refused batch is dropped, not retried.** Keeping it would block every
batch behind it forever — the spool is a FIFO, so one permanently
unacceptable batch would stop a session's worth of good ones. What makes
dropping safe is that the journal files are still on disk: the pilot can
upload the session through the form (`UC-01`), and the status line tells
them to.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass

from client import Outcome, Result, Sender, backoff_delay
from spool import Spool

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class DrainStep:
    """What one call to `drain_once` did, for the status line and the tests."""

    sent: bool
    result: Result | None = None
    waiting_for: float = 0.0

    @property
    def idle(self) -> bool:
        return not self.sent and self.waiting_for <= 0.0


class Uploader:
    """Owns the spool and the sending policy.

    Thread-safe in the one way it needs to be: EDMC's journal thread calls
    `submit`, the sender thread calls `drain_once`, and both go through the
    spool's own lock. The mutable state here — `stopped`, `status`,
    `_retry_after` — is set by the sender thread and read by the UI thread,
    which is why it is guarded.
    """

    def __init__(self, spool: Spool, sender: Sender) -> None:
        self.spool = spool
        self.sender = sender
        self._lock = threading.Lock()
        self._retry_after = 0.0
        self._stopped = False
        self._status = "Idle."
        self.wake = threading.Event()

    # -- state the UI reads -------------------------------------------------

    @property
    def stopped(self) -> bool:
        """True once the server refused the token (`UC-02` 3a).

        Nothing is sent while this is set, and nothing clears it but a
        configuration change: the pilot has to paste a new token, and until
        they do, retrying is pointless and looks like an attack.
        """
        with self._lock:
            return self._stopped

    @property
    def status(self) -> str:
        with self._lock:
            return self._status

    def _set_status(self, message: str) -> None:
        with self._lock:
            self._status = message

    def resume(self) -> None:
        """Clear the stop, after the pilot changed the configuration."""
        with self._lock:
            self._stopped = False
            self._retry_after = 0.0
            self._status = "Idle."
        self.wake.set()

    # -- the two entry points ----------------------------------------------

    def submit(self, *, fid: str, cmdr: str | None, lines: list[str], now: float) -> int:
        """Spool a batch for sending. Returns its spool id.

        Spooled *before* any attempt to send it, not after a failure. A
        batch that only reaches the spool once the request has failed is a
        batch lost to a crash between the two (`UC-02` 2a is about the
        server being unreachable; this is about EDMC not being there any
        more).
        """
        batch_id = self.spool.add(fid=fid, cmdr=cmdr, lines=lines, now=now)
        self.wake.set()
        return batch_id

    def drain_once(self, now: float) -> DrainStep:
        """Try to send the oldest spooled batch, if one is due.

        Returns without sending when the spool is empty, when the token has
        been refused, or when the backoff window has not elapsed.
        """
        if self.stopped:
            return DrainStep(sent=False)

        with self._lock:
            retry_after = self._retry_after
        if now < retry_after:
            return DrainStep(sent=False, waiting_for=retry_after - now)

        batch = self.spool.next_batch()
        if batch is None:
            return DrainStep(sent=False)

        result = self.sender.send(fid=batch.fid, cmdr=batch.cmdr, lines=batch.lines)

        if result.outcome is Outcome.ACCEPTED:
            self.spool.acknowledge(batch.id)
            with self._lock:
                self._retry_after = 0.0
            remaining = self.spool.pending()
            suffix = f" {remaining} batch(es) still queued." if remaining else ""
            self._set_status(result.message + suffix)
            return DrainStep(sent=True, result=result)

        if result.outcome is Outcome.REFUSED:
            self.spool.acknowledge(batch.id)
            if result.token_rejected:
                with self._lock:
                    self._stopped = True
            else:
                logger.warning(
                    "sich.batch_refused",
                    extra={"status": result.status, "lines": batch.line_count},
                )
            self._set_status(result.message)
            return DrainStep(sent=True, result=result)

        self.spool.record_failure(batch.id, result.message)
        delay = backoff_delay(batch.attempts)
        with self._lock:
            self._retry_after = now + delay
        self._set_status(
            f"{result.message} Retrying in {delay:.0f}s "
            f"({self.spool.pending_lines()} lines queued)."
        )
        return DrainStep(sent=True, result=result, waiting_for=delay)


__all__ = ["DrainStep", "Uploader"]
