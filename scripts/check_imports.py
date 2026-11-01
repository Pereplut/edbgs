"""Import every entry point in a fresh interpreter.

`make check` runs `ruff` and `mypy --strict`, and neither of them notices a
circular import. This session produced the proof: moving one function into
`edbgs.metrics` created a cycle with `edbgs.worker.jobs`, so **every** entry
point died with

    ImportError: cannot import name 'compute_parse_failure_rate' from
    partially initialized module 'edbgs.metrics'

and `mypy --strict` reported success on 182 files. The application could not
start and all three gates were green.

**Each module gets its own subprocess, and that is the whole point.** Testing
this in one process proves almost nothing: a cycle only fails when it is
entered *fresh*, so once `pytest` has imported `edbgs.metrics` through some
other test, `import edbgs.worker.jobs` succeeds and the bug is invisible.
That is exactly why the test suite missed it while a bare
`python -c "import edbgs.main"` found it immediately.

Importing is also all this does. It does not call `main()` or connect to
anything, so it needs no database, no Redis and no configuration - which is
what lets it sit in `make check` beside the linters rather than in the `db`
test tier.

Not part of a deployment.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# The four processes `docker-compose.yml` starts, plus the CLI. Every one of
# these is a thing that must be able to start; a module reachable only from
# one of them is covered transitively, which is the point of checking entry
# points rather than listing every module.
ENTRY_POINTS = (
    "edbgs.main",  # ASGI target for `web`
    "edbgs.worker.settings",  # `arq edbgs.worker.settings.WorkerSettings`
    "edbgs.eddn",  # `python -m edbgs.eddn`
    "edbgs.cli",  # `python -m edbgs.cli`
)

# Dev helpers. They are not deployed, but a broken one is discovered at the
# moment someone needs it - during a restore, or while seeding a load dataset.
SCRIPTS = (
    "healthcheck",
    "seed",
    "loadtest",
    "journal_corpus",
    "make_synthetic_fixtures",
    "check_imports",
)

# The plugin, which must import with **no** `edbgs` on the path at all
# (CLAUDE.md: it "must not import `edbgs`"). `load.py` is deliberately absent:
# it is the only module allowed to touch EDMC and tkinter, neither of which
# exists here, so importing it would fail for a reason that is not a bug.
PLUGIN_MODULES = ("batcher", "client", "settings", "spool", "uploader")


def _run(module: str, *, path_entries: list[str], isolated: bool) -> str | None:
    """Import `module` in a subprocess. Returns an error summary, or None.

    `isolated` drops the repository's own `src` from the path, which is how
    the plugin's "must not import `edbgs`" rule is actually enforced rather
    than merely asserted: if a plugin module has grown an `edbgs` import, the
    import fails here instead of working by accident on a developer's machine.
    """
    # The real environment minus every `EDBGS_*`: a stray setting in the shell
    # must not decide whether importing works, and a settings default that
    # only validates under someone's local configuration is a bug this should
    # catch. Everything else is inherited - an empty environment is not a
    # stricter test, it is a broken interpreter (clearing `PATH` on Windows
    # fails Winsock initialisation with `WinError 10106` before any of our
    # code runs).
    env = {k: v for k, v in os.environ.items() if not k.startswith("EDBGS_")}
    env["PYTHONPATH"] = os.pathsep.join(path_entries)
    result = subprocess.run(  # noqa: S603 - fixed argv, module names from this file
        [sys.executable, "-c", f"import {module}"],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=str(REPO_ROOT) if not isolated else str(REPO_ROOT / "plugin" / "sich"),
        env=env,
    )
    if result.returncode == 0:
        return None
    # The last line is the exception; the traceback above it is noise here.
    tail = (result.stderr or result.stdout).strip().splitlines()
    return tail[-1] if tail else f"exit {result.returncode}"


def check() -> list[tuple[str, str]]:
    """Import everything. Returns `(module, error)` for each failure."""
    failures: list[tuple[str, str]] = []

    app_path = [str(REPO_ROOT / "src"), str(REPO_ROOT / "scripts")]
    for module in (*ENTRY_POINTS, *SCRIPTS):
        error = _run(module, path_entries=app_path, isolated=False)
        if error is not None:
            failures.append((module, error))

    plugin_path = [str(REPO_ROOT / "plugin" / "sich")]
    for module in PLUGIN_MODULES:
        error = _run(module, path_entries=plugin_path, isolated=True)
        if error is not None:
            failures.append((f"plugin/{module}", error))

    return failures


def main() -> int:
    total = len(ENTRY_POINTS) + len(SCRIPTS) + len(PLUGIN_MODULES)
    print(f"Importing {total} modules, each in its own interpreter ...")
    failures = check()

    if failures:
        print(f"\n{len(failures)} failed to import:\n", file=sys.stderr)
        for module, error in failures:
            print(f"  {module}\n      {error}", file=sys.stderr)
        print(
            "\nNote that `ruff` and `mypy --strict` pass on a circular import; "
            "this is the check that does not.",
            file=sys.stderr,
        )
        return 1

    print(f"OK: all {total} import cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
