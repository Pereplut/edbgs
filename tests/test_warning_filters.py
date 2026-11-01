"""The suppressed warning is suppressed narrowly.

`pyproject.toml` silences one `RuntimeWarning`: asyncpg's `Connection._cancel`
coroutine being collected unrun, which happens because pytest-asyncio closes
each test's event loop the instant the test ends while asyncpg is relying on
it to still be running. There is nothing in this repository to change - the
coroutine is created after that point, from a transport callback with no
project frames in its traceback.

Suppressing a warning is how a real bug goes unnoticed, so the filter has to
stay narrow and that is what these tests are for. "Coroutine was never
awaited" is one of the most useful warnings Python emits: it is how you learn
that someone forgot an `await` and a function silently did nothing at all. A
blanket `ignore::RuntimeWarning` would throw that away to tidy one line of
output.

The filter is read out of `pyproject.toml` rather than copied here, so these
tests track the real configuration instead of a duplicate that could drift
from it.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _filters() -> list[str]:
    with (REPO_ROOT / "pyproject.toml").open("rb") as handle:
        config = tomllib.load(handle)
    filters = config["tool"]["pytest"]["ini_options"]["filterwarnings"]
    assert isinstance(filters, list)
    return [str(entry) for entry in filters]


def _message_patterns() -> list[str]:
    """The message regex of every `ignore` filter.

    A pytest filter is `action:message:category:module:lineno`.
    """
    patterns = []
    for entry in _filters():
        parts = entry.split(":")
        if parts[0] == "ignore" and len(parts) > 1 and parts[1]:
            patterns.append(parts[1])
    return patterns


def test_there_is_exactly_one_suppression() -> None:
    """A list that grew would mean this file's reasoning no longer covers it."""
    assert len(_filters()) == 1


def test_nothing_is_ignored_wholesale() -> None:
    """An `ignore` with an empty message silences a whole category."""
    for entry in _filters():
        parts = entry.split(":")
        assert parts[0] != "ignore" or (len(parts) > 1 and parts[1]), (
            f"{entry!r} silences an entire warning category"
        )


def test_the_filter_matches_the_asyncpg_warning_it_is_for() -> None:
    message = "coroutine 'Connection._cancel' was never awaited"
    assert any(re.match(pattern, message) for pattern in _message_patterns())


def test_it_does_not_match_someone_elses_forgotten_await() -> None:
    """The property that matters. Each of these is a real bug - a coroutine
    that was called and never awaited, so the work silently did not happen -
    and every one must still reach the output."""
    others = [
        "coroutine 'ingest_journal_file' was never awaited",
        "coroutine 'purge_raw_events' was never awaited",
        "coroutine 'Connection.close' was never awaited",
        "coroutine 'maintenance.is_enabled' was never awaited",
        "coroutine was never awaited",
    ]
    patterns = _message_patterns()
    for message in others:
        assert not any(re.match(pattern, message) for pattern in patterns), (
            f"{message!r} is suppressed; the filter is too broad"
        )


def test_the_dot_in_the_coroutine_name_is_escaped() -> None:
    """`Connection._cancel` written as `Connection.` + any character would
    also swallow `Connection_cancel` or `ConnectionXcancel`. Small, but the
    whole value of this filter is its precision."""
    patterns = _message_patterns()
    assert not any(
        re.match(pattern, "coroutine 'ConnectionX_cancel' was never awaited")
        for pattern in patterns
    )
