# Standard library
import logging
import os
import stat
from pathlib import Path
from types import SimpleNamespace

# Third party
import pytest

# Internal
from app.services.logs import names
from app.services.logs.names import LogName, LogNotFoundError, list_files, open_log, parse

ALLOWED = {
    "server.log": LogName("server"),
    "server.log.1": LogName("server", suffix=".1"),
    "server.log.99": LogName("server", suffix=".99"),
    "security.log": LogName("security"),
    "security.log.2026-12-29": LogName("security", suffix=".2026-12-29"),
    "runs/1.log": LogName("run", 1),
    "runs/12.log.1": LogName("run", 12, ".1"),
    "runs/9223372036854775807.log": LogName("run", 9223372036854775807),
}
REFUSED = [
    "",
    "server",
    "server.log.0",
    "server.log.05",
    "server.log.100",
    "server.log.-1",
    "SERVER.LOG",
    "Server.log",
    "server.LOG",
    "server.log.",
    "server.log ",
    " server.log",
    "server.log\n",
    "server.log\x00",
    "server.log:stream",
    "server.log::$DATA",
    "C:server.log",
    "C:\\log\\server.log",
    "/server.log",
    "./server.log",
    "../server.log",
    "log/server.log",
    "runs/../server.log",
    "runs\\1.log",
    "runs//1.log",
    "runs/0.log",
    "runs/01.log",
    "runs/1.log.2",
    "runs/1.log.1.1",
    "runs/12345678901234567890.log",
    "runs/\uff11.log",
    "runs/abc.log",
    "runs/1",
    "runs/",
    "security.log.1",
    "security.log.2026-1-01",
    "security.log.\uff12026-12-29",
    "security.log.2026-12-29.1",
    "2025-01-01.log",
    "2025-01-01T10_00.log",
    "notes.txt",
]


@pytest.mark.parametrize("text", list(ALLOWED))
def test_an_allowlisted_name_parses_and_rebuilds_itself(text: str, tmp_path: Path) -> None:
    name = parse(text)
    assert name == ALLOWED[text]
    assert name.relpath == text
    assert name.path(tmp_path) == tmp_path.joinpath(*text.split("/"))


@pytest.mark.parametrize("text", REFUSED)
def test_anything_else_is_not_found_with_no_detail(text: str) -> None:
    with pytest.raises(LogNotFoundError) as caught:
        parse(text)
    assert str(caught.value) == "no such log file"


def make(log_dir: Path, *relpaths: str) -> None:
    for relpath in relpaths:
        path = log_dir / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(f"{relpath}\n".encode())


def test_open_reads_a_plain_file_and_refuses_a_missing_one(tmp_path: Path) -> None:
    make(tmp_path, "server.log", "runs/3.log")
    with open_log(tmp_path, parse("runs/3.log")) as handle:
        assert handle.read() == b"runs/3.log\n"
    with pytest.raises(LogNotFoundError):
        open_log(tmp_path, parse("runs/4.log"))
    with pytest.raises(LogNotFoundError):
        open_log(tmp_path, parse("security.log"))


@pytest.mark.parametrize("relpath", ["server.log", "runs/3.log"])
def test_a_link_in_a_files_place_is_never_followed(relpath: str, tmp_path: Path) -> None:
    secret = tmp_path / "outside.txt"
    secret.write_bytes(b"not a log\n")
    log_dir = tmp_path / "log"
    (log_dir / "runs").mkdir(parents=True)
    (log_dir / relpath).symlink_to(secret)
    with pytest.raises(LogNotFoundError):
        open_log(log_dir, parse(relpath))
    assert list_files(log_dir) == []


def test_a_folder_in_a_files_place_is_refused(tmp_path: Path) -> None:
    (tmp_path / "server.log.2").mkdir()
    with pytest.raises(LogNotFoundError):
        open_log(tmp_path, parse("server.log.2"))
    assert list_files(tmp_path) == []


def test_a_runs_folder_that_is_a_link_is_never_followed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    outside = tmp_path / "elsewhere"
    make(outside, "1.log")
    log_dir = tmp_path / "log"
    make(log_dir, "server.log")
    (log_dir / "runs").symlink_to(outside, target_is_directory=True)
    with pytest.raises(LogNotFoundError):
        open_log(log_dir, parse("runs/1.log"))
    caplog.set_level(logging.WARNING)
    assert [file.name.relpath for file in list_files(log_dir)] == ["server.log"]
    refused = f"log file left alone: a link or not a plain file or folder path={log_dir / 'runs'}"
    assert [r.getMessage() for r in caplog.records] == [refused, refused]


def test_a_plain_runs_folder_lists_its_logs_without_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    make(tmp_path, "runs/1.log")
    caplog.set_level(logging.WARNING)
    assert [file.name.relpath for file in list_files(tmp_path)] == ["runs/1.log"]
    assert caplog.records == []


def test_a_reparse_point_is_refused_as_windows_shows_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make(tmp_path, "server.log", "server.log.1")
    real = Path.lstat

    def junction(self: Path) -> object:
        found = real(self)
        if self.name != "server.log.1":
            return found
        reparse = stat.FILE_ATTRIBUTE_REPARSE_POINT
        return SimpleNamespace(
            st_mode=found.st_mode,
            st_file_attributes=reparse,
            st_reparse_tag=0xA0000003,
        )

    monkeypatch.setattr(Path, "lstat", junction)
    with pytest.raises(LogNotFoundError):
        open_log(tmp_path, parse("server.log.1"))
    with open_log(tmp_path, parse("server.log")) as handle:
        assert handle.read() == b"server.log\n"


def refused(path: Path) -> str:
    return f"log file left alone: a link or not a plain file or folder path={path}"


def test_a_file_swapped_after_the_check_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    make(tmp_path, "server.log.1")
    other = tmp_path / "other"
    other.write_bytes(b"swapped in\n")
    real = os.open

    def swap_then_open(path: Path, flags: int) -> int:
        os.replace(other, path)
        return real(path, flags)

    monkeypatch.setattr(names.os, "open", swap_then_open)
    with pytest.raises(LogNotFoundError):
        open_log(tmp_path, parse("server.log.1"))
    assert [r.getMessage() for r in caplog.records] == [refused(tmp_path / "server.log.1")]


def test_a_link_swapped_in_after_the_check_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    make(tmp_path, "server.log.1")
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"not a log\n")
    real = os.open

    def swap_then_open(path: Path, flags: int) -> int:
        os.unlink(path)
        os.symlink(outside, path)
        return real(path, flags)

    monkeypatch.setattr(names.os, "open", swap_then_open)
    with pytest.raises(LogNotFoundError):
        open_log(tmp_path, parse("server.log.1"))
    assert [r.getMessage() for r in caplog.records] == [refused(tmp_path / "server.log.1")]


def test_a_link_to_the_checked_file_itself_swapped_in_is_still_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    make(tmp_path, "server.log.1")
    moved = tmp_path / "moved"
    real = os.open

    def swap_then_open(path: Path, flags: int) -> int:
        os.replace(path, moved)
        os.symlink(moved, path)
        return real(path, flags)

    monkeypatch.setattr(names.os, "open", swap_then_open)
    with pytest.raises(LogNotFoundError):
        open_log(tmp_path, parse("server.log.1"))
    assert [r.getMessage() for r in caplog.records] == [refused(tmp_path / "server.log.1")]


def test_the_list_holds_only_allowlisted_plain_files_newest_first(tmp_path: Path) -> None:
    make(
        tmp_path,
        "server.log",
        "server.log.2",
        "security.log",
        "security.log.2026-12-01",
        "runs/3.log",
        "runs/3.log.1",
        "2025-01-01.log",
        "notes.txt",
        "runs/abc.log",
        "runs/server.log",
        "SERVER.LOG.1",
    )
    order = [
        "runs/3.log.1",
        "server.log.2",
        "security.log.2026-12-01",
        "runs/3.log",
        "security.log",
        "server.log",
    ]
    for age, relpath in enumerate(order):
        os.utime(tmp_path / relpath, (1_000_000 - age, 1_000_000 - age))
    found = list_files(tmp_path)
    assert [file.name.relpath for file in found] == order
    assert found[0].size == len(b"runs/3.log.1\n")


def test_no_log_folder_lists_nothing(tmp_path: Path) -> None:
    assert list_files(tmp_path / "absent") == []


@pytest.mark.parametrize(
    ("relpath", "active", "reason"),
    [
        ("server.log", True, "server.log is being written"),
        ("server.log.1", False, None),
        ("security.log", True, "removed only after SECURITY_LOG_DAYS"),
        ("security.log.2026-12-01", False, "removed only after SECURITY_LOG_DAYS"),
        ("runs/5.log", True, "run 5 has not ended"),
        ("runs/5.log.1", True, "run 5 has not ended"),
        ("runs/6.log", False, None),
        ("runs/6.log.1", False, None),
    ],
)
def test_what_is_active_and_what_is_kept(relpath: str, active: bool, reason: str | None) -> None:
    name = parse(relpath)
    assert name.active({5}) is active
    kept = name.kept_because({5})
    assert kept is None if reason is None else kept is not None and reason in kept


@pytest.mark.parametrize("relpath", ["server.log", "security.log"])
def test_a_linked_log_is_left_out_of_the_list_and_refused_with_a_warning(
    relpath: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    make(tmp_path, "outside.txt", "runs/1.log")
    (tmp_path / relpath).symlink_to(tmp_path / "outside.txt")
    caplog.set_level(logging.WARNING)
    assert [file.name.relpath for file in list_files(tmp_path)] == ["runs/1.log"]
    with pytest.raises(LogNotFoundError):
        open_log(tmp_path, parse(relpath))
    expected = (
        f"log file left alone: a link or not a plain file or folder path={tmp_path / relpath}"
    )
    assert [r.getMessage() for r in caplog.records] == [expected, expected]


def test_a_plain_log_is_listed_and_opened_without_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    make(tmp_path, "server.log", "security.log")
    caplog.set_level(logging.WARNING)
    assert len(list_files(tmp_path)) == 2
    open_log(tmp_path, parse("server.log")).close()
    assert caplog.records == []


def test_a_file_gone_between_the_check_and_the_open_is_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make(tmp_path, "server.log.1")
    real = os.open

    def gone_then_open(path: Path, flags: int) -> int:
        os.unlink(path)
        return real(path, flags)

    monkeypatch.setattr(names.os, "open", gone_then_open)
    with pytest.raises(LogNotFoundError):
        open_log(tmp_path, parse("server.log.1"))


def test_any_other_failure_to_open_is_logged_and_raised_as_it_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    make(tmp_path, "server.log.1")

    def refused(path: Path, flags: int) -> int:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(names.os, "open", refused)
    caplog.set_level(logging.WARNING)
    with pytest.raises(PermissionError):
        open_log(tmp_path, parse("server.log.1"))
    assert [r.getMessage() for r in caplog.records] == [
        "log file not opened path=server.log.1 error_type=PermissionError "
        "error=[Errno 13] Permission denied"
    ]
