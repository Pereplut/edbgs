"""EDMC entry points for the Sich plugin.

Implements `FR-ING-05`, `FR-API-02` and `UC-02`: the pilot installs this,
pastes an API token, and their journal reaches the site without touching
the upload form.

**What EDMC gives us, and why we do not open the journal ourselves.**
06-PLAN.md says "tail", and EDMC is already the tailer: it watches the
active journal, handles the game rotating to a new file mid-session, and
calls `journal_entry` once per line with the entry already parsed. A second
tailer in this process would duplicate that, fight it for the same handle
on Windows, and have to re-implement rotation to no benefit. So the plugin
consumes EDMC's callback and re-serialises each entry as one JSON line
(`D-33`).

That re-serialisation is safe because of how the server deduplicates: the
event hash is over *canonical* JSON of the payload, not over the original
text (03-ARCHITECTURE.md "Dedup"), so a line this plugin rebuilt and the
same line read from the file produce the same hash and the second one
stores nothing (`FR-ING-08`).

**Everything slow happens on our own thread.** `journal_entry` runs on
EDMC's journal thread, and blocking it stalls every other plugin and
EDMC's own display. So the callback does nothing but append to a batch,
and one background thread owns the spool, the HTTP request and the
backoff.

This module is the only part of the plugin that imports EDMC or tkinter;
the policy it drives — batching, spooling, retrying, classifying responses
— lives in sibling modules with no such imports, which is what lets the
test suite run it without EDMC installed.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import ttk
from typing import Any

# EDMC loads this file by path. Putting its own directory first on the path
# is what makes `import spool` find the sibling module rather than anything
# else a different plugin happens to have installed.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from batcher import (  # noqa: E402 - must follow the sys.path line above
    DEFAULT_MAX_LINES,
    DEFAULT_MAX_SECONDS,
    Batcher,
)
from client import BatchSender, UrllibTransport  # noqa: E402
from settings import (  # noqa: E402
    ENABLED_KEY,
    MAX_LINES_KEY,
    MAX_SECONDS_KEY,
    TOKEN_KEY,
    URL_KEY,
    PluginSettings,
    problems,
)
from spool import Spool  # noqa: E402
from uploader import Uploader  # noqa: E402

PLUGIN_NAME = "Sich"
SPOOL_FILENAME = "spool.sqlite3"

# How often the sender thread wakes when nothing nudged it. Short enough
# that a batch closed by the timer is sent promptly, long enough to be
# invisible: the thread is asleep on an Event the rest of the time.
TICK_SECONDS = 2.0

logger = logging.getLogger(f"EDMC.{PLUGIN_NAME}")


class PluginState:
    """Everything the plugin owns between `plugin_start3` and `plugin_stop`."""

    def __init__(self, plugin_dir: str) -> None:
        self.plugin_dir = plugin_dir
        self.settings = _read_settings()
        self.batcher = Batcher(
            max_lines=self.settings.max_lines,
            max_seconds=self.settings.max_seconds,
        )
        self.spool = Spool(Path(plugin_dir) / SPOOL_FILENAME)
        self.uploader = Uploader(
            self.spool,
            BatchSender(
                base_url=self.settings.url,
                token=self.settings.token,
                transport=UrllibTransport(),
            ),
        )
        self.stopping = threading.Event()
        self.thread: threading.Thread | None = None
        self.status_var: tk.StringVar | None = None
        self.url_var: tk.StringVar | None = None
        self.token_var: tk.StringVar | None = None
        self.enabled_var: tk.BooleanVar | None = None

    def start(self) -> None:
        self.thread = threading.Thread(
            target=self._run, name=f"{PLUGIN_NAME}-sender", daemon=True
        )
        self.thread.start()

    def _run(self) -> None:
        """The sender loop: close a due batch, drain the spool, sleep.

        One thread, and it never raises out of itself. An exception escaping
        here would silently end uploading for the rest of the session, with
        the plugin still looking installed — so the loop logs and continues,
        which is the same rule the EDDN subscriber follows for one bad
        message.
        """
        while not self.stopping.is_set():
            try:
                now = time.monotonic()
                if self.batcher.due(now):
                    self._close_batch(now)
                step = self.uploader.drain_once(now)
                wait = (
                    min(step.waiting_for, TICK_SECONDS)
                    if step.waiting_for > 0
                    else TICK_SECONDS
                )
            except Exception:  # noqa: BLE001 - the loop must outlive one failure
                logger.exception("sich.sender_loop_failed")
                wait = TICK_SECONDS

            self.uploader.wake.wait(timeout=wait)
            self.uploader.wake.clear()
            self.refresh_status()

    def _close_batch(self, now: float) -> None:
        batch = self.batcher.flush()
        if batch is None:
            return
        self.uploader.submit(
            fid=batch.fid, cmdr=batch.cmdr, lines=batch.lines, now=now
        )

    def refresh_status(self) -> None:
        if self.status_var is None:
            return
        pending = self.batcher.pending
        text = self.uploader.status
        if self.uploader.stopped:
            text = f"Stopped: {text}"
        elif pending:
            text = f"{text} {pending} line(s) batching."
        # Tk variables are not thread-safe to *create* off the main thread,
        # but assigning to one is, and this is the documented way EDMC
        # plugins update their own status line.
        self.status_var.set(text)

    def record(self, *, fid: str, cmdr: str | None, entry: dict[str, Any]) -> None:
        """Add one journal entry to the open batch (`UC-02` step 1)."""
        if not self.settings.is_active or self.uploader.stopped:
            return
        try:
            line = json.dumps(entry, separators=(",", ":"))
        except (TypeError, ValueError):
            # EDMC synthesises a few entries of its own; one that will not
            # serialise is not worth losing the session over.
            logger.debug("sich.unserialisable_entry", extra={"event": entry.get("event")})
            return

        ready = self.batcher.add(fid=fid, cmdr=cmdr, line=line, now=time.monotonic())
        if ready is not None:
            self.uploader.submit(
                fid=ready.fid, cmdr=ready.cmdr, lines=ready.lines, now=time.monotonic()
            )

    def stop(self) -> None:
        """Flush what is open into the spool, then stop the thread.

        The open batch is spooled rather than sent: `plugin_stop` runs while
        EDMC is shutting down, and a 20-second HTTP timeout there would hang
        the application. Spooling it means the next session sends it, which
        is what the spool is for.
        """
        self._close_batch(time.monotonic())
        self.stopping.set()
        self.uploader.wake.set()
        thread = self.thread
        if thread is not None:
            thread.join(timeout=5.0)
        self.spool.close()


state: PluginState | None = None


def _edmc_config() -> Any | None:
    """EDMC's config object, or None when we are not running inside EDMC.

    One import, in one place, so the "this module only exists inside EDMC"
    caveat is stated once rather than at every call site — and so the test
    suite, which has no EDMC, takes a documented path rather than an
    exception.
    """
    try:
        # Provided by EDMC at runtime; absent from this repository's
        # dependencies by design, since the plugin is installed into EDMC
        # rather than packaged with it — hence the ignore, which is the
        # whole reason this import lives in one function.
        from config import config  # type: ignore[import-not-found]
    except ImportError:  # pragma: no cover - only outside EDMC
        return None
    return config


def _read_settings() -> PluginSettings:
    """Read EDMC's config, falling back to defaults outside EDMC."""
    config = _edmc_config()
    if config is None:
        return PluginSettings()

    return PluginSettings(
        url=str(config.get_str(URL_KEY) or ""),
        token=str(config.get_str(TOKEN_KEY) or ""),
        max_lines=int(config.get_int(MAX_LINES_KEY) or DEFAULT_MAX_LINES),
        max_seconds=float(config.get_int(MAX_SECONDS_KEY) or DEFAULT_MAX_SECONDS),
        # Defaults to on: a pilot who installed the plugin and pasted a
        # token meant to upload. `get_bool` takes the default, so an unset
        # key is not read as `False`.
        enabled=bool(config.get_bool(ENABLED_KEY, default=True)),
    )


def plugin_start3(plugin_dir: str) -> str:
    """EDMC entry point. Returns the name shown in its plugin list."""
    global state
    state = PluginState(plugin_dir)
    state.start()
    logger.info("sich.started")
    return PLUGIN_NAME


def plugin_stop() -> None:
    global state
    if state is not None:
        state.stop()
        state = None
    logger.info("sich.stopped")


def plugin_app(parent: tk.Widget) -> tk.Widget:
    """The one-line status EDMC shows in its main window."""
    frame = tk.Frame(parent)
    label = tk.Label(frame, text=f"{PLUGIN_NAME}:")
    label.grid(row=0, column=0, sticky=tk.W)
    if state is not None:
        state.status_var = tk.StringVar(value=state.settings.describe())
        tk.Label(frame, textvariable=state.status_var).grid(row=0, column=1, sticky=tk.W)
    return frame


def plugin_prefs(parent: tk.Widget, cmdr: str | None, is_beta: bool) -> tk.Widget:
    """The settings tab: URL, token, batch size (`06-PLAN.md`: token config)."""
    frame = ttk.Frame(parent)
    if state is None:
        return frame

    state.url_var = tk.StringVar(value=state.settings.url)
    state.token_var = tk.StringVar(value=state.settings.token)
    state.enabled_var = tk.BooleanVar(value=state.settings.enabled)

    ttk.Label(frame, text="Sich URL").grid(row=0, column=0, sticky=tk.W, padx=4, pady=2)
    ttk.Entry(frame, textvariable=state.url_var, width=40).grid(
        row=0, column=1, sticky=tk.EW, padx=4, pady=2
    )
    ttk.Label(frame, text="API token").grid(row=1, column=0, sticky=tk.W, padx=4, pady=2)
    # `show="*"`: the token is a credential, and EDMC's settings window is
    # the sort of thing that ends up in a screenshot.
    ttk.Entry(frame, textvariable=state.token_var, width=40, show="*").grid(
        row=1, column=1, sticky=tk.EW, padx=4, pady=2
    )
    ttk.Checkbutton(frame, text="Upload journals to Sich", variable=state.enabled_var).grid(
        row=2, column=0, columnspan=2, sticky=tk.W, padx=4, pady=2
    )
    ttk.Label(
        frame,
        text=(
            "Create a token with the `ingest` scope on your Sich profile "
            "page. It is shown once."
        ),
        wraplength=360,
        justify=tk.LEFT,
    ).grid(row=3, column=0, columnspan=2, sticky=tk.W, padx=4, pady=6)
    return frame


def prefs_changed(cmdr: str | None, is_beta: bool) -> None:
    """Persist the settings and pick them up without a restart."""
    if state is None:
        return
    config = _edmc_config()
    if config is None:  # pragma: no cover - only outside EDMC
        return

    url = (state.url_var.get() if state.url_var else "").strip()
    token = (state.token_var.get() if state.token_var else "").strip()
    enabled = bool(state.enabled_var.get()) if state.enabled_var else True

    config.set(URL_KEY, url)
    config.set(TOKEN_KEY, token)
    config.set(ENABLED_KEY, enabled)

    state.settings = _read_settings()
    state.uploader.sender = BatchSender(
        base_url=state.settings.url,
        token=state.settings.token,
        transport=UrllibTransport(),
    )
    # A new token is the fix for a refusal, so changing it clears the stop
    # (`UC-02` 3a) and the spooled batches are tried again.
    state.uploader.resume()

    found = problems(url, token)
    if found:
        logger.warning("sich.settings_incomplete", extra={"problems": found})
    state.refresh_status()


def journal_entry(
    cmdr: str | None,
    is_beta: bool,
    system: str | None,
    station: str | None,
    entry: dict[str, Any],
    state_dict: dict[str, Any],
) -> None:
    """EDMC's per-line callback. Does nothing slow (see the module docstring).

    **Beta is dropped.** `is_beta` is EDMC's flag for the game's beta or
    Legacy client, and `FR-ING-15` rejects Legacy outright — sending it
    would be rejected server-side anyway, after costing a request and a
    worker job. The galaxy gate still runs there; this just saves the trip.

    **`FID` comes from the game's own lines.** EDMC's `state` carries it,
    and it is the identity the server verifies the batch against
    (03-ARCHITECTURE.md Stage 1). Without one there is nothing to attribute
    the lines to, so they are dropped rather than guessed at.
    """
    if state is None or is_beta:
        return
    fid = state_dict.get("FID") if isinstance(state_dict, dict) else None
    if not isinstance(fid, str) or not fid:
        return
    state.record(fid=fid, cmdr=cmdr, entry=entry)


__all__ = [
    "PLUGIN_NAME",
    "PluginState",
    "journal_entry",
    "plugin_app",
    "plugin_prefs",
    "plugin_start3",
    "plugin_stop",
    "prefs_changed",
]
