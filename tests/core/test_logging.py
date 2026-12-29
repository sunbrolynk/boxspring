# Standard library
import logging
import re
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

# Third party
import pytest

# Internal
from app.core.logging import configure_logging, log_failure, run_logging, set_rotation
from app.core.logging.handlers import SERVER_LOG_BACKUPS, SERVER_LOG_BYTES


@pytest.fixture(autouse=True)
def restore_logging() -> Iterator[None]:
    root = logging.getLogger()
    saved = (root.level, root.handlers[:])
    libraries = {name: logging.getLogger(name).level for name in ("httpx", "httpcore")}
    yield
    for handler in root.handlers:
        if handler not in saved[1]:
            handler.close()
    root.setLevel(saved[0])
    root.handlers[:] = saved[1]
    for name, level in libraries.items():
        logging.getLogger(name).setLevel(level)
    set_rotation(SERVER_LOG_BYTES, SERVER_LOG_BACKUPS)


@pytest.mark.parametrize(("debug", "level"), [(False, logging.INFO), (True, logging.DEBUG)])
def test_root_level_follows_debug_and_http_libraries_stay_at_warning(
    debug: bool, level: int
) -> None:
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.DEBUG)
    configure_logging(debug)
    assert logging.getLogger().level == level
    for name in ("httpx", "httpcore"):
        assert logging.getLogger(name).getEffectiveLevel() == logging.WARNING
        assert not logging.getLogger(name).isEnabledFor(logging.INFO)


class CannotFetchError(Exception):
    pass


@pytest.mark.parametrize(
    ("old_format", "old_args", "call"),
    [
        (
            "gallery failed id=%d error_type=%s error=%s",
            (300000, "CannotFetchError", "boom"),
            lambda log, e: log_failure(log, "gallery failed", e, id=300000),
        ),
        (
            "search failed query=%r error_type=%s error=%s",
            ("tag:a b", "CannotFetchError", "boom"),
            lambda log, e: log_failure(log, "search failed", e, query=repr("tag:a b")),
        ),
        (
            "database prepare failed path=%s error_type=%s error=%s",
            ("/data/db.sqlite", "CannotFetchError", "boom"),
            lambda log, e: log_failure(log, "database prepare failed", e, path="/data/db.sqlite"),
        ),
        (
            "database prepare failed path=%s state=%s error_type=%s error=%s",
            ("/data/db.sqlite", "rust", "CannotFetchError", "boom"),
            lambda log, e: log_failure(
                log, "database prepare failed", e, path="/data/db.sqlite", state="rust"
            ),
        ),
        (
            "metadata run stopped error_type=%s error=%s%s",
            ("CannotFetchError", "boom", "; 3 galleries not fetched"),
            lambda log, e: log_failure(
                log, "metadata run stopped", e, suffix="; 3 galleries not fetched"
            ),
        ),
        (
            "metadata run stopped error_type=%s error=%s%s",
            ("CannotFetchError", "boom", " file=/x/downloadme.txt"),
            lambda log, e: log_failure(
                log, "metadata run stopped", e, suffix=" file=/x/downloadme.txt"
            ),
        ),
    ],
)
def test_failure_lines_read_exactly_as_the_hand_written_ones_did(
    old_format: str,
    old_args: tuple[object, ...],
    call: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    call(logging.getLogger("t"), CannotFetchError("boom"))
    [record] = caplog.records
    assert record.getMessage() == old_format % old_args
    assert record.levelno == logging.ERROR
    assert record.exc_info is None and record.stack_info is None


def test_level_and_error_type_can_be_set_by_the_caller(caplog: pytest.LogCaptureFixture) -> None:
    error = CannotFetchError("wrapped")
    log_failure(logging.getLogger("t"), "page try failed", error, level=logging.WARNING, page="p")
    log_failure(logging.getLogger("t"), "gallery download failed", error, error_type="OSError")
    first, second = caplog.records
    assert first.levelno == logging.WARNING
    assert first.getMessage() == "page try failed page=p error_type=CannotFetchError error=wrapped"
    assert second.getMessage() == ("gallery download failed error_type=OSError error=wrapped")


@pytest.mark.parametrize("event", ["100% failed", "bad %s here", "%(name)s", "%d%%"])
def test_a_percent_sign_in_the_event_is_logged_as_written(
    event: str, caplog: pytest.LogCaptureFixture
) -> None:
    log_failure(logging.getLogger("t"), event, ValueError("50%s off"), path="%s%d")
    assert caplog.records[0].getMessage() == (
        f"{event} path=%s%d error_type=ValueError error=50%s off"
    )


def test_only_the_given_values_reach_the_log_and_never_a_traceback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    try:
        raise ValueError("cause holding secret-header-value")
    except ValueError as cause:
        error = CannotFetchError("plain message")
        error.__cause__ = cause
    log_failure(logging.getLogger("t"), "x failed", error, id=1)
    [record] = caplog.records
    assert record.args == (1, "CannotFetchError", error, "")
    assert record.exc_info is None
    assert "secret-header-value" not in caplog.text


def test_the_server_log_rolls_over_and_keeps_its_backup_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_rotation(300, 2)
    configure_logging(False, tmp_path / "log")
    for n in range(40):
        logging.getLogger("t").info("line %02d %s", n, "x" * 40)
    names = sorted(p.name for p in (tmp_path / "log").glob("server.log*"))
    assert names == ["server.log", "server.log.1", "server.log.2"]
    assert all(p.stat().st_size <= 300 for p in (tmp_path / "log").glob("server.log*"))
    assert "line 39" in (tmp_path / "log" / "server.log").read_text(encoding="utf-8")


def test_an_unwritable_log_folder_raises_and_keeps_the_handlers(tmp_path: Path) -> None:
    (tmp_path / "file").write_text("in the way", encoding="utf-8")
    before = logging.getLogger().handlers[:]
    with pytest.raises(OSError):
        configure_logging(False, tmp_path / "file" / "log")
    assert logging.getLogger().handlers == before


def test_without_a_console_only_the_file_handler_is_added(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "stderr", None)
    configure_logging(False, tmp_path / "log")
    kinds = [type(h).__name__ for h in logging.getLogger().handlers]
    assert kinds == ["RotatingFileHandler", "DailyFileHandler"]
    monkeypatch.undo()
    configure_logging(False, tmp_path / "log")
    kinds = [type(h).__name__ for h in logging.getLogger().handlers]
    assert kinds == ["RotatingFileHandler", "DailyFileHandler", "StreamHandler"]


def server_lines(tmp_path: Path) -> list[str]:
    return (tmp_path / "log" / "server.log").read_text(encoding="utf-8").splitlines()


def test_lines_carry_the_local_offset_and_escape_line_breaks_in_values(tmp_path: Path) -> None:
    configure_logging(False, tmp_path / "log")
    title = "first\nforged] INFO app: second\u2028third\rfourth\x1bfifth\ttab"
    logging.getLogger("app.t").info("gallery title=%s", title)
    [line] = server_lines(tmp_path)
    assert re.fullmatch(
        r"\[\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d\] INFO    app\.t: gallery title=.*", line
    )
    assert line.endswith(
        "title=first\\nforged] INFO app: second\\u2028third\\rfourth\\x1bfifth\ttab"
    )


def test_a_run_file_holds_only_its_own_runs_lines(tmp_path: Path) -> None:
    configure_logging(False, tmp_path / "log")
    both_in = threading.Barrier(2, timeout=5)
    both_logged = threading.Barrier(2, timeout=5)

    def run(run_id: int) -> None:
        with run_logging(run_id, tmp_path / "log"):
            both_in.wait()
            logging.getLogger("app.t").info("inside %d", run_id)
            both_logged.wait()
        logging.getLogger("app.t").info("after %d", run_id)

    threads = [threading.Thread(target=run, args=(n,)) for n in (1, 2)]
    for thread in threads:
        thread.start()
    logging.getLogger("app.t").info("outside every run")
    for thread in threads:
        thread.join(timeout=10)
    for run_id in (1, 2):
        lines = (tmp_path / "log" / "runs" / f"{run_id}.log").read_text(encoding="utf-8")
        assert [line.split("] ", 1)[1] for line in lines.splitlines()] == [
            f"INFO    app.t run={run_id}: inside {run_id}"
        ]
    server = [line.split("] ", 1)[1] for line in server_lines(tmp_path)]
    assert sorted(server) == sorted(
        [
            "INFO    app.t run=1: inside 1",
            "INFO    app.t run=2: inside 2",
            "INFO    app.t: outside every run",
            "INFO    app.t: after 1",
            "INFO    app.t: after 2",
        ]
    )
    assert len(logging.getLogger().handlers) == 3  # both run handlers removed
