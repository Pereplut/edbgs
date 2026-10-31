"""The backup and restore scripts, and the runbook that drives them.

Covers what can be asserted without `pg_dump`: `NFR-OPS-02`'s scripts parse,
and their refusal paths refuse. The dump/restore round trip itself needs
Postgres' client binaries, which live in the `postgres` container and not on
a CI runner, so it stays a documented manual exercise
(`docs/RUNBOOK-backup-restore.md` §4) rather than a test that would be
skipped everywhere and therefore prove nothing.

What *is* worth automating is the part that bites at the worst moment: a
syntax error in a disaster-recovery script is discovered during the disaster.
`sh -n` costs nothing and catches it now. The refusals matter for the same
reason - `restore.sh` with a forgotten argument must not touch the live
database, and that is a behaviour, not a comment.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = REPO_ROOT / "scripts"
BACKUP = SCRIPTS / "backup.sh"
RESTORE = SCRIPTS / "restore.sh"
RUNBOOK = REPO_ROOT / "docs" / "RUNBOOK-backup-restore.md"

SH = shutil.which("sh") or shutil.which("bash")
requires_sh = pytest.mark.skipif(SH is None, reason="no POSIX shell on PATH")


class TestTheyExist:
    def test_both_scripts_are_present(self) -> None:
        assert BACKUP.is_file()
        assert RESTORE.is_file()

    def test_the_runbook_is_present(self) -> None:
        """`NFR-OPS-02` is a *documented* command; the script alone is not it."""
        assert RUNBOOK.is_file()

    def test_the_runbook_names_both_scripts(self) -> None:
        """A runbook that does not mention the tooling it drives is a trap."""
        text = RUNBOOK.read_text(encoding="utf-8")
        assert "./scripts/backup.sh" in text
        assert "./scripts/restore.sh" in text

    def test_the_runbook_covers_restoring_from_an_encrypted_dump(self) -> None:
        """`NFR-PRIV-04` asks for exactly this, not just for encryption."""
        text = RUNBOOK.read_text(encoding="utf-8")
        assert "gpg" in text
        assert "passphrase" in text


@requires_sh
class TestTheyParse:
    """A syntax error here surfaces during an outage. Catch it now."""

    @pytest.mark.parametrize("script", [BACKUP, RESTORE], ids=["backup", "restore"])
    def test_it_is_valid_posix_shell(self, script: Path) -> None:
        assert SH is not None
        result = subprocess.run(  # noqa: S603 - fixed argv, repo-local path
            [SH, "-n", str(script)], capture_output=True, text=True, timeout=30
        )
        assert result.returncode == 0, result.stderr


@requires_sh
class TestTheyRefuse:
    """The refusals are the safety features, so they are the behaviour to pin.

    None of these reach Postgres: each is refused before any database work,
    which is why they need no services.
    """

    @staticmethod
    def _run(script: Path, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        assert SH is not None
        merged = {**os.environ, **env}
        return subprocess.run(  # noqa: S603 - fixed argv, repo-local path
            [SH, str(script), *args],
            capture_output=True,
            text=True,
            timeout=60,
            env=merged,
            cwd=str(REPO_ROOT),
        )

    def test_restore_without_a_target_refuses(self) -> None:
        """The target is required *because* the default must not be the live
        database: a forgotten argument would otherwise overwrite production."""
        result = self._run(RESTORE, "some-archive.sql.gpg")
        assert result.returncode == 64, result.stderr
        assert "usage:" in result.stdout + result.stderr

    def test_restore_with_no_arguments_refuses(self) -> None:
        result = self._run(RESTORE)
        assert result.returncode == 64, result.stderr

    def test_backup_without_a_passphrase_file_refuses(self) -> None:
        """No passphrase, no backup - never an unencrypted fallback
        (`NFR-PRIV-04`)."""
        result = self._run(
            BACKUP,
            EDBGS_BACKUP_PASSPHRASE_FILE=str(REPO_ROOT / "no-such-passphrase-file"),
        )
        assert result.returncode == 1, result.stdout
        assert "passphrase" in result.stderr

    def test_restore_without_a_passphrase_file_refuses(self, tmp_path: Path) -> None:
        archive = tmp_path / "archive.sql.gpg"
        archive.write_bytes(b"not really an archive")
        result = self._run(
            RESTORE,
            str(archive),
            "edbgs_target_that_is_never_created",
            EDBGS_BACKUP_PASSPHRASE_FILE=str(REPO_ROOT / "no-such-passphrase-file"),
        )
        assert result.returncode == 1, result.stdout
        assert "passphrase" in result.stderr

    def test_restore_of_a_missing_archive_refuses(self, tmp_path: Path) -> None:
        passphrase = tmp_path / "pass"
        passphrase.write_text("x", encoding="utf-8")
        result = self._run(
            RESTORE,
            str(tmp_path / "absent.sql.gpg"),
            "edbgs_target_that_is_never_created",
            EDBGS_BACKUP_PASSPHRASE_FILE=str(passphrase),
        )
        assert result.returncode == 1, result.stdout
        assert "cannot read" in result.stderr


@requires_sh
class TestTheTruncationGuard:
    """The trap the scripts exist for, exercised with a stub `docker compose`.

    Pipe `pg_dump` into `gpg` and a dump that dies halfway still yields an
    encrypted file and a zero exit status - a plausible archive that restores
    into a silently incomplete database. Both guards are checked here because
    they catch different failures: `pipefail` sees a non-zero dump, and the
    end-of-dump marker check sees a truncated dump that exited 0.
    """

    @staticmethod
    def _backup_with_stub(
        tmp_path: Path, *, stub_body: str, stub_exit: int
    ) -> subprocess.CompletedProcess[str]:
        assert SH is not None
        stub = tmp_path / "fake-compose"
        stub.write_text(
            f"#!/usr/bin/env sh\nprintf -- '{stub_body}'\nexit {stub_exit}\n",
            encoding="utf-8",
        )
        stub.chmod(0o755)

        passphrase = tmp_path / "pass"
        passphrase.write_text("test-passphrase\n", encoding="utf-8")
        out_dir = tmp_path / "backups"

        if shutil.which("gpg") is None:
            pytest.skip("gpg not installed")

        return subprocess.run(  # noqa: S603 - fixed argv, repo-local path
            [SH, str(BACKUP)],
            capture_output=True,
            text=True,
            timeout=120,
            cwd=str(REPO_ROOT),
            env={
                **os.environ,
                "EDBGS_COMPOSE": str(stub),
                "EDBGS_BACKUP_PASSPHRASE_FILE": str(passphrase),
                "EDBGS_BACKUP_DIR": str(out_dir),
            },
        )

    def test_a_dump_that_fails_midway_leaves_no_archive(self, tmp_path: Path) -> None:
        result = self._backup_with_stub(
            tmp_path,
            stub_body="-- PostgreSQL database dump\\nCREATE TABLE x (i int);\\n",
            stub_exit=2,
        )
        assert result.returncode == 1
        assert list((tmp_path / "backups").glob("*.gpg")) == []

    def test_a_truncated_dump_that_exits_zero_leaves_no_archive(
        self, tmp_path: Path
    ) -> None:
        """`pipefail` cannot see this one; only the marker check can."""
        result = self._backup_with_stub(
            tmp_path,
            stub_body="-- PostgreSQL database dump\\nCREATE TABLE x (i int);\\n",
            stub_exit=0,
        )
        assert result.returncode == 1
        assert "complete dump" in result.stderr
        assert list((tmp_path / "backups").glob("*.gpg")) == []

    def test_a_complete_dump_is_accepted(self, tmp_path: Path) -> None:
        """The counterpart: the guards must not reject a good dump.

        Without this, both tests above would pass against a script that
        refused everything.
        """
        result = self._backup_with_stub(
            tmp_path,
            stub_body=(
                "-- PostgreSQL database dump\\nCREATE TABLE x (i int);\\n"
                "-- PostgreSQL database dump complete\\n"
            ),
            stub_exit=0,
        )
        assert result.returncode == 0, result.stderr
        archives = list((tmp_path / "backups").glob("*.gpg"))
        assert len(archives) == 1

    def test_the_archive_is_not_plaintext(self, tmp_path: Path) -> None:
        """`NFR-PRIV-04`: what lands on disk must be ciphertext."""
        self._backup_with_stub(
            tmp_path,
            stub_body=(
                "-- PostgreSQL database dump\\nCREATE TABLE secret_table (i int);\\n"
                "-- PostgreSQL database dump complete\\n"
            ),
            stub_exit=0,
        )
        archive = next((tmp_path / "backups").glob("*.gpg"))
        assert b"secret_table" not in archive.read_bytes()
