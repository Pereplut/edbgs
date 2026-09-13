"""Structured logging tests.

Implements NFR-OPS-03: "Structured JSON logs" — `configure_logging` output
must parse as JSON and carry level and message fields.

Assumption: `configure_logging()` is callable with no required arguments
(reading level/env from `get_settings()` internally), since the interface
contract given to this test suite does not specify its parameter list. If
the real signature requires arguments, this is the one place to update.
"""

from __future__ import annotations

import json
import logging
import uuid

import pytest


def test_configure_logging_emits_json_with_level_and_message(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from edbgs.logging import configure_logging

    configure_logging()

    marker = f"edbgs-log-test-{uuid.uuid4()}"
    logger = logging.getLogger("edbgs.test")
    logger.info(marker)

    for handler in logging.getLogger().handlers:
        handler.flush()

    captured = capsys.readouterr()
    candidate_lines = captured.out.splitlines() + captured.err.splitlines()

    matching_records = []
    for line in candidate_lines:
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict) and record.get("message") == marker:
            matching_records.append(record)

    assert matching_records, (
        f"no structured JSON log line found containing marker {marker!r}; "
        f"captured stdout+stderr lines: {candidate_lines!r}"
    )

    record = matching_records[-1]
    assert "level" in record, f"log record has no 'level' field: {record!r}"
    assert record["level"].upper() == "INFO"
    assert record["message"] == marker


def test_configure_logging_is_idempotent_and_reconfigurable(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Calling configure_logging() more than once (e.g. across test modules,
    or app reload) must not raise and must not stop emitting structured logs.
    """
    from edbgs.logging import configure_logging

    configure_logging()
    configure_logging()

    marker = f"edbgs-log-test-repeat-{uuid.uuid4()}"
    logging.getLogger("edbgs.test").warning(marker)
    for handler in logging.getLogger().handlers:
        handler.flush()

    captured = capsys.readouterr()
    lines = captured.out.splitlines() + captured.err.splitlines()
    found = False
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict) and record.get("message") == marker:
            assert record.get("level", "").upper() == "WARNING"
            found = True

    assert found, f"expected marker not found after repeated configure_logging(): {lines!r}"


class TestLogExtra:
    """`log_extra` exists because of a bug that only appears at INFO.

    `Logger.makeRecord` raises `KeyError: Attempt to overwrite 'filename' in
    LogRecord` when `extra` carries a reserved name — and only when the level
    is enabled, so a test suite running at the default WARNING never builds
    the record and never sees it. That is how an ingest job that logged
    `extra={"filename": ...}` passed every test and then failed on the first
    real upload.
    """

    def test_a_reserved_key_is_renamed_rather_than_dropped(self) -> None:
        from edbgs.logging import log_extra

        safe = log_extra(filename="Journal.log", cmdr_id=7)
        assert safe == {"log_filename": "Journal.log", "cmdr_id": 7}

    def test_logging_with_a_reserved_key_no_longer_raises(self) -> None:
        import logging as stdlib_logging

        from edbgs.logging import configure_logging, log_extra

        configure_logging("INFO")
        logger = stdlib_logging.getLogger("edbgs.test.reserved")

        # Without the helper this is a KeyError, not a log line.
        logger.info("test.event", extra=log_extra(filename="x.log", module="y", name="z"))

    def test_the_raw_form_still_raises_so_the_helper_is_not_optional(self) -> None:
        import logging as stdlib_logging

        from edbgs.logging import configure_logging

        configure_logging("INFO")
        logger = stdlib_logging.getLogger("edbgs.test.reserved")

        with pytest.raises(KeyError, match="filename"):
            logger.info("test.event", extra={"filename": "x.log"})
