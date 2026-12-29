# Standard library
import logging
import os
import time
from collections.abc import Collection
from datetime import timedelta
from pathlib import Path

# Third party
import pytest

# Internal
from app.core.logging import handlers, local_time
from app.services.logs import retention
from app.services.logs.names import LogName, LogNotFoundError
from app.services.logs.retention import (
    LogAccessError,
    LogInUseError,
    apply_retention,
    delete_log,
)

MB = 1024 * 1024


def make(log_dir: Path, relpath: str, size: int = 10) -> Path:
    path = log_dir / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


def left(log_dir: Path) -> set[str]:
    return {path.relative_to(log_dir).as_posix() for path in log_dir.rglob("*") if path.is_file()}


def run(
    log_dir: Path,
    *,
    server_files: int = 5,
    security_days: int = 30,
    max_bytes: int = 0,
    active_runs: Collection[int] = (),
) -> None:
    apply_retention(
        log_dir,
        server_files=server_files,
        security_days=security_days,
        max_bytes=max_bytes,
        active_runs=active_runs,
    )


def retention_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("log retention")]


def day(days_ago: int) -> str:
    return (local_time(time.time()).date() - timedelta(days=days_ago)).isoformat()


UNTOUCHABLE = ("server.log", "security.log", "2025-01-01.log", "2025-01-01T10_00.log", "notes.txt")


def test_server_backups_past_the_kept_count_go_and_nothing_else(tmp_path: Path) -> None:
    for relpath in (*UNTOUCHABLE, "server.log.1", "server.log.3", "server.log.4", "server.log.12"):
        make(tmp_path, relpath)
    run(tmp_path, server_files=3)
    assert left(tmp_path) == {*UNTOUCHABLE, "server.log.1", "server.log.3"}


def test_security_days_older_than_kept_go_and_0_keeps_every_day(tmp_path: Path) -> None:
    for relpath in UNTOUCHABLE:
        make(tmp_path, relpath)
    names = {n: f"security.log.{day(n)}" for n in (0, 29, 30, 31, 400)}
    for relpath in [*names.values(), "security.log.2026-13-45"]:
        make(tmp_path, relpath)
    run(tmp_path, security_days=0)
    assert len(left(tmp_path)) == len(UNTOUCHABLE) + 6
    run(tmp_path, security_days=30)
    assert left(tmp_path) == {
        *UNTOUCHABLE,
        names[0],
        names[29],
        names[30],
        "security.log.2026-13-45",
    }


def test_over_the_budget_the_oldest_ended_runs_go_whole_until_it_fits(tmp_path: Path) -> None:
    make(tmp_path, "2025-01-01.log", 50 * MB)
    make(tmp_path, "server.log", MB)
    make(tmp_path, "security.log", MB)
    make(tmp_path, "runs/1.log", MB)
    make(tmp_path, "runs/2.log", MB)
    make(tmp_path, "runs/2.log.1", MB)
    make(tmp_path, "runs/3.log", MB)
    make(tmp_path, "runs/4.log", MB)
    # 7 MB of app logs; 4 MB allowed; run 1 is still going.
    run(tmp_path, max_bytes=4 * MB, active_runs={1})
    assert left(tmp_path) == {
        "2025-01-01.log",
        "server.log",
        "security.log",
        "runs/1.log",
        "runs/4.log",
    }


def test_exactly_at_the_budget_nothing_goes_and_0_is_no_budget(tmp_path: Path) -> None:
    for relpath in ("server.log", "runs/1.log", "runs/2.log"):
        make(tmp_path, relpath, MB)
    run(tmp_path, max_bytes=3 * MB)
    run(tmp_path, max_bytes=0)
    assert len(left(tmp_path)) == 3
    run(tmp_path, max_bytes=3 * MB - 1)
    assert left(tmp_path) == {"server.log", "runs/2.log"}


def test_expired_files_count_as_gone_before_the_budget(tmp_path: Path) -> None:
    make(tmp_path, "server.log.9", 2 * MB)
    make(tmp_path, "runs/1.log", MB)
    run(tmp_path, server_files=5, max_bytes=MB)
    assert left(tmp_path) == {"runs/1.log"}


def test_an_over_budget_folder_with_nothing_left_to_delete_warns(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    make(tmp_path, "server.log", 2 * MB)
    caplog.set_level(logging.INFO)
    run(tmp_path, max_bytes=MB)
    assert any("still over LOG_MAX_MB" in r.getMessage() for r in caplog.records)
    caplog.clear()
    run(tmp_path, max_bytes=2 * MB)
    assert not any("still over LOG_MAX_MB" in r.getMessage() for r in caplog.records)


def test_a_link_named_like_a_log_is_never_removed_nor_followed(tmp_path: Path) -> None:
    outside = make(tmp_path, "outside/keep.txt", MB)
    log_dir = tmp_path / "log"
    make(log_dir, "server.log")
    (log_dir / "server.log.9").symlink_to(outside)
    (log_dir / "runs").mkdir()
    (log_dir / "runs" / "5.log").symlink_to(outside)
    run(log_dir, max_bytes=1)
    assert outside.read_bytes() == b"x" * MB
    assert (log_dir / "server.log.9").is_symlink() and (log_dir / "runs" / "5.log").is_symlink()


def test_one_start_and_one_end_line_also_when_nothing_goes(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    make(tmp_path, "server.log", 7)
    run(tmp_path)
    [start, end] = retention_lines(caplog)
    assert start == "log retention start"
    assert end.startswith("log retention end outcome=success duration_ms=")
    assert end.endswith(" deleted=0 bytes_freed=0 total_bytes=7")
    caplog.clear()
    make(tmp_path, "server.log.8", 5)
    run(tmp_path)
    [_start, end] = retention_lines(caplog)
    assert end.endswith(" deleted=1 bytes_freed=5 total_bytes=7")


def test_a_file_that_will_not_go_is_logged_and_the_rest_still_go(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    make(tmp_path, "server.log.7")
    make(tmp_path, "server.log.8")
    make(tmp_path, "server.log.9")
    # Newest first is the order they go in, so the stuck one goes first.
    for age, name in enumerate(("server.log.8", "server.log.7", "server.log.9")):
        os.utime(tmp_path / name, (1_000_000 - age, 1_000_000 - age))
    real = Path.unlink

    def stuck(self: Path, missing_ok: bool = False) -> None:
        if self.name == "server.log.8":
            raise PermissionError(13, "Permission denied")
        real(self, missing_ok)

    monkeypatch.setattr(Path, "unlink", stuck)
    caplog.set_level(logging.INFO)
    run(tmp_path)
    assert left(tmp_path) == {"server.log.8"}
    [_start, end] = retention_lines(caplog)
    assert "outcome=failed" in end and "deleted=2" in end
    assert any(
        r.getMessage().startswith("log file not removed path=server.log.8") for r in caplog.records
    )


def test_a_folder_that_cannot_be_read_ends_failed_without_raising(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unreadable(_log_dir: Path) -> list[object]:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(retention, "list_files", unreadable)
    caplog.set_level(logging.INFO)
    run(tmp_path)
    [_start, end] = retention_lines(caplog)
    assert "outcome=failed" in end and 'reason="log folder not read"' in end


def security_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "app.auth.logs"]


def test_a_rotated_or_ended_runs_file_is_deleted_with_a_security_line(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    make(tmp_path, "server.log.2", 12)
    make(tmp_path, "runs/7.log.1", 3)
    caplog.set_level(logging.INFO)
    delete_log(tmp_path, "server.log.2", {8})
    delete_log(tmp_path, "runs/7.log.1", {8})
    assert left(tmp_path) == set()
    assert security_lines(caplog) == [
        "log file deleted path=server.log.2 bytes=12",
        "log file deleted path=runs/7.log.1 bytes=3",
    ]


@pytest.mark.parametrize(
    ("relpath", "reason"),
    [
        ("server.log", "server.log is being written"),
        ("security.log", "removed only after SECURITY_LOG_DAYS"),
        ("security.log.2026-12-01", "removed only after SECURITY_LOG_DAYS"),
        ("runs/8.log", "run 8 has not ended"),
        ("runs/8.log.1", "run 8 has not ended"),
    ],
)
def test_a_file_in_use_or_kept_by_a_rule_is_refused_with_a_security_line(
    relpath: str, reason: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    make(tmp_path, relpath)
    caplog.set_level(logging.INFO)
    with pytest.raises(LogInUseError, match=reason):
        delete_log(tmp_path, relpath, {8})
    assert left(tmp_path) == {relpath}
    [line] = security_lines(caplog)
    assert line.startswith(f"log file delete refused path={relpath} reason=")
    assert reason in line


@pytest.mark.parametrize("relpath", ["runs/9.log", "../server.log", "2025-01-01.log"])
def test_a_missing_or_unknown_name_is_not_found_with_a_security_line(
    relpath: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    make(tmp_path / "log", "2025-01-01.log")
    make(tmp_path, "server.log")
    caplog.set_level(logging.INFO)
    with pytest.raises(LogNotFoundError):
        delete_log(tmp_path / "log", relpath, ())
    assert security_lines(caplog) == [
        f'log file delete refused path={relpath} reason="no such log file"'
    ]
    assert left(tmp_path) == {"log/2025-01-01.log", "server.log"}


def test_a_link_in_a_logs_place_is_not_found_and_its_target_stays(tmp_path: Path) -> None:
    outside = make(tmp_path, "keep.txt")
    (tmp_path / "log").mkdir()
    (tmp_path / "log" / "server.log.1").symlink_to(outside)
    with pytest.raises(LogNotFoundError):
        delete_log(tmp_path / "log", "server.log.1", ())
    assert outside.exists() and (tmp_path / "log" / "server.log.1").is_symlink()


def test_a_file_another_program_holds_open_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make(tmp_path, "runs/3.log")

    def held(self: Path, missing_ok: bool = False) -> None:
        error = PermissionError(13, "The process cannot access the file")
        error.winerror = 32  # type: ignore[attr-defined]
        raise error

    monkeypatch.setattr(Path, "unlink", held)
    with pytest.raises(LogInUseError, match="open in another program"):
        delete_log(tmp_path, "runs/3.log", ())


def test_any_other_refused_permission_is_logged_and_never_called_in_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    make(tmp_path, "runs/3.log")

    def denied(self: Path, missing_ok: bool = False) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "unlink", denied)
    caplog.set_level(logging.INFO)
    with pytest.raises(LogAccessError, match="permission to delete the file was refused"):
        delete_log(tmp_path, "runs/3.log", ())
    assert [r.getMessage() for r in caplog.records] == [
        "log file not deleted path=runs/3.log error_type=PermissionError "
        "error=[Errno 13] Permission denied"
    ]
    assert security_lines(caplog) == []


class RecordingHandler:
    def __init__(self, events: list[str]) -> None:
        self.events = events

    def acquire(self) -> None:
        self.events.append("acquire")

    def release(self) -> None:
        self.events.append("release")


def test_a_server_backup_is_unlinked_holding_the_server_handlers_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make(tmp_path, "server.log.3")
    make(tmp_path, "runs/3.log")
    events: list[str] = []
    real = Path.unlink

    def unlink(self: Path, missing_ok: bool = False) -> None:
        events.append(f"unlink {self.name}")
        real(self, missing_ok)

    monkeypatch.setattr(handlers, "_server_handler", RecordingHandler(events))
    monkeypatch.setattr(Path, "unlink", unlink)
    delete_log(tmp_path, "server.log.3", ())
    delete_log(tmp_path, "runs/3.log", ())
    assert events == ["acquire", "unlink server.log.3", "release", "unlink 3.log"]


def test_a_file_swapped_for_a_link_before_its_turn_is_logged_and_the_rest_still_go(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    make(tmp_path, "server.log.8")
    make(tmp_path, "server.log.9")
    real = retention.checked

    def swapped(log_dir: Path, name: LogName) -> tuple[Path, os.stat_result | None]:
        if name.suffix == ".8":
            raise LogNotFoundError
        return real(log_dir, name)

    monkeypatch.setattr(retention, "checked", swapped)
    caplog.set_level(logging.INFO)
    run(tmp_path)
    assert left(tmp_path) == {"server.log.8"}
    [_start, end] = retention_lines(caplog)
    assert "outcome=failed" in end and "deleted=1" in end
