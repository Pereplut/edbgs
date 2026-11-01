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
from concurrent.futures import ThreadPoolExecutor, as_completed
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
    """Import everything. Returns `(module, error)` for each failure.

    **Concurrently**, which is not a micro-optimisation. Each of the four app
    entry points is its own interpreter loading fastapi, sqlalchemy and
    pydantic - about 2 s each on a healthy machine, and the whole set run
    serially costs more than half a minute. Concurrently the total is roughly
    one import, because every subprocess is spent waiting rather than
    computing: threads are the right tool and the GIL is not involved.
    Measured at 2.7 s against 30 s serial.

    That margin matters more than it looks. During one spell on the
    development machine the figures were 15.5 s per import and 18 s for this
    whole check - and a no-op `python -c "pass"` was simultaneously 657 ms
    against a normal 97 ms, the same ~7x factor. The slowdown was below
    Python, in process startup and file I/O alike, and had nothing to do with
    these imports; it simply multiplies by however many interpreters you
    start. Serially that spell would have cost four minutes.
    """
    app_path = [str(REPO_ROOT / "src"), str(REPO_ROOT / "scripts")]
    plugin_path = [str(REPO_ROOT / "plugin" / "sich")]

    # `(label, module, path, isolated)`. The label is what a failure prints:
    # a plugin module is named `plugin/client` so it is not mistaken for a
    # top-level one.
    jobs: list[tuple[str, str, list[str], bool]] = [
        *((m, m, app_path, False) for m in (*ENTRY_POINTS, *SCRIPTS)),
        *((f"plugin/{m}", m, plugin_path, True) for m in PLUGIN_MODULES),
    ]

    failures: list[tuple[str, str]] = []
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futures = {
            pool.submit(_run, module, path_entries=path, isolated=isolated): label
            for label, module, path, isolated in jobs
        }
        for future in as_completed(futures):
            error = future.result()
            if error is not None:
                failures.append((futures[future], error))

    # Sorted, so the output does not depend on which subprocess finished
    # first - a check whose output reorders between runs is a check nobody
    # can diff.
    return sorted(failures)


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
