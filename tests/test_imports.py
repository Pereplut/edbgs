"""Every entry point imports in a fresh interpreter.

The gap this closes is specific and was demonstrated, not imagined: in Phase
9 a function moved into `edbgs.metrics` created a cycle with
`edbgs.worker.jobs`, and **every** entry point then failed with "partially
initialized module" while `ruff` and `mypy --strict` both reported success.
Verified again when this test was written - with the imports sorted, both
gates pass a real cycle. Three green checks and an application that cannot
start.

Here as well as in `make check` because CI runs the gates individually
(`.github/workflows/ci.yml`) rather than through make, so a check that lived
only in the Makefile would not guard a pull request.

Subprocesses, one per module, and that is the entire point: a cycle only
fails when it is entered *fresh*. By the time `pytest` has imported
`edbgs.metrics` through some other test, `import edbgs.worker.jobs` succeeds
and the bug is invisible - which is exactly why the suite missed it and a
bare `python -c "import edbgs.main"` did not. An in-process version of this
test would pass against the broken tree.

No services needed: importing does not call `main()` or connect to anything.
"""

from __future__ import annotations

from check_imports import ENTRY_POINTS, PLUGIN_MODULES, SCRIPTS, check


def test_everything_imports_in_a_fresh_interpreter() -> None:
    failures = check()
    assert failures == [], "\n".join(
        f"{module}: {error}" for module, error in failures
    )


def test_the_four_deployed_processes_are_all_covered() -> None:
    """`docker-compose.yml` starts four things. A list that quietly lost one
    would still pass the test above."""
    assert set(ENTRY_POINTS) == {
        "edbgs.main",
        "edbgs.worker.settings",
        "edbgs.eddn",
        "edbgs.cli",
    }


def test_the_plugin_list_excludes_load_py() -> None:
    """`load.py` is the only plugin module allowed to touch EDMC and tkinter,
    neither of which is installed here, so importing it would fail for a
    reason that is not a bug (`D-33`, CLAUDE.md layout)."""
    assert "load" not in PLUGIN_MODULES


def test_the_dev_scripts_are_covered() -> None:
    """Not deployed, but a broken one is found at the moment it is needed -
    mid-restore, or while seeding a load dataset."""
    assert {"healthcheck", "seed", "loadtest"} <= set(SCRIPTS)
