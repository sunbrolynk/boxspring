# Standard library
import os
import re
import sqlite3
import stat
import sys
import zipfile
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path

# Third party
import pytest

# Internal
from app.cli import main as cli
from app.core.config import IGNORED_KEYS, SETTING_KEYS
from app.db.adopt import prepare_database
from tests.conftest import BEHIND_KINDS, FakeClock, build_db_behind
from tests.core.logging.test_format import SENTINEL_CONFIGURED, SENTINEL_TEXT
from tests.services.logs.test_reader import plain_lines, write
from tests.support import restored_logging, serve


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.chdir(tmp_path)
    for key in (*SETTING_KEYS, *IGNORED_KEYS, "TZ"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "db" / "db.sqlite"))
    monkeypatch.setenv("LIBRARY_PATH", str(tmp_path / "library"))
    monkeypatch.setenv("LOG_PATH", str(tmp_path / "log"))
    with restored_logging():
        yield


@pytest.fixture
def log_dir(tmp_path: Path) -> Path:
    return tmp_path / "log"


def logs(*argv: str) -> int:
    return cli.main(["logs", *argv])


def shown(out: str) -> list[tuple[str, int, str]]:
    """Each printed line as (everything before ` | `, its number, the line)."""
    found = []
    for line in out.split("\n"):
        if line:
            prefix, _bar, text = line.partition(" | ")
            assert re.fullmatch(r"[> ]? *[0-9]+", prefix), line
            found.append((prefix, int(prefix.lstrip(" >")), text))
    return found


def server_log(log_dir: Path) -> str:
    return (log_dir / "server.log").read_text(encoding="utf-8")


def test_the_list_shows_path_kind_size_and_time_in_timezone(
    log_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("TIMEZONE", "Asia/Tokyo")
    write(log_dir, "runs/4.log", "x\n")
    write(log_dir, "notes.txt", "mine\n")
    assert logs("list") == 0
    header, *rows = capsys.readouterr().out.strip("\n").split("\n")
    assert header.split() == ["path", "kind", "bytes", "modified"]
    table = {row.split()[0]: row.split() for row in rows}
    assert set(table) == {"server.log", "security.log", "runs/4.log"}
    assert table["runs/4.log"][1:3] == ["run", "2"]
    assert all(row[3].endswith("+09:00") for row in table.values())
    assert "logs list end outcome=success" in server_log(log_dir)


def test_the_settings_stored_in_the_database_are_the_ones_used(
    tmp_path: Path, log_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    prepare_database(tmp_path / "db" / "db.sqlite").dispose()
    assert logs("list") == 0
    with closing(sqlite3.connect(tmp_path / "db" / "db.sqlite")) as connection, connection:
        for key, value in (("TIMEZONE", '"Asia/Kolkata"'), ("LIBRARY_SPLIT", "1000")):
            connection.execute("UPDATE app_setting SET value = ? WHERE key = ?", (value, key))
    capsys.readouterr()
    assert logs("list") == 0
    rows = capsys.readouterr().out.strip("\n").split("\n")[1:]
    assert rows
    assert all(row.endswith("+05:30") for row in rows)
    assert logs("bundle", "--out", "b.zip") == 0
    with zipfile.ZipFile(tmp_path / "b.zip") as archive:
        summary = archive.read("summary.txt").decode()
    assert "LIBRARY_SPLIT: 1000\n" in summary
    assert "timezone: Asia/Kolkata (from stored)\n" in summary


def test_show_numbers_every_line_as_the_api_does(
    tmp_path: Path,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with serve(tmp_path / "app", clock) as server:
        log_dir = server.settings.log_path
        monkeypatch.setenv("LOG_PATH", str(log_dir))
        monkeypatch.setenv("DATABASE_PATH", str(server.settings.database_path))
        write(log_dir, "server.log.1", plain_lines(300) + "[t] ERROR   app.x: boom\n\ttrace\n")
        api = server.http.get("/api/logs/file", params={"path": "server.log.1"}).json()
        api_lines = {line["n"]: line for line in api["lines"]}
        assert logs("show", "server.log.1") == 0
        whole = shown(capsys.readouterr().out)
        assert [n for _mark, n, _text in whole] == sorted(api_lines) == list(range(1, 303))
        for _mark, n, text in whole:
            prefix = text.removesuffix(api_lines[n]["text"])
            assert prefix != text or api_lines[n]["time"] is None
        assert logs("show", "server.log.1", "--line", "120", "--context", "3") == 0
        window = shown(capsys.readouterr().out)
    assert [n for _mark, n, _text in window] == [117, 118, 119, 120, 121, 122, 123]
    assert [prefix for prefix, _n, _text in window] == [
        f"{'>' if n == 120 else ' '}{n:>6}" for n in range(117, 124)
    ]
    assert [text for _mark, _n, text in window] == [
        text for _mark, n, text in whole if 117 <= n <= 123
    ]


def test_the_pointer_form_is_shorthand_for_line(
    log_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write(log_dir, "runs/12.log", plain_lines(400))
    assert logs("show", "runs/12.log", "--line", "340") == 0
    by_option = capsys.readouterr().out
    assert logs("show", "runs/12.log:340") == 0
    assert capsys.readouterr().out == by_option
    assert [n for _mark, n, _text in shown(by_option)] == list(range(335, 346))


def test_no_numbers_prints_the_lines_as_they_are(
    log_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = "[t] INFO    app.x: one | two\n\tcontinued\n"
    write(log_dir, "runs/2.log", body)
    assert logs("show", "runs/2.log", "--no-numbers") == 0
    assert capsys.readouterr().out == body
    assert logs("show", "runs/2.log:2", "--no-numbers", "--context", "0") == 0
    assert capsys.readouterr().out == "\tcontinued\n"


def test_level_and_grep_keep_only_matching_records(
    log_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write(
        log_dir,
        "runs/2.log",
        "[t] INFO    app.x: Needle one\n[t] WARNING app.x: two\n\tneedle\n[t] ERROR   app.x: three\n",
    )
    assert logs("show", "runs/2.log", "--level", "WARNING") == 0
    assert [n for _m, n, _t in shown(capsys.readouterr().out)] == [2, 3, 4]
    assert logs("show", "runs/2.log", "--grep", "NEEDLE") == 0
    assert [n for _m, n, _t in shown(capsys.readouterr().out)] == [1, 2, 3]
    assert logs("show", "runs/2.log", "--grep", "absent") == 0
    captured = capsys.readouterr()
    assert (captured.out, "no lines to show" in captured.err) == ("", True)


def test_tail_reads_the_end_and_says_when_lines_were_left_out(
    log_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write(log_dir, "runs/2.log", plain_lines(10))
    assert logs("show", "runs/2.log", "--tail", "80") == 0
    captured = capsys.readouterr()
    assert [n for _m, n, _t in shown(captured.out)] == [9, 10]
    assert "earlier lines left out" in captured.err
    assert logs("show", "runs/2.log", "--tail", "400") == 0
    captured = capsys.readouterr()
    assert len(shown(captured.out)) == 10
    assert "earlier lines left out" not in captured.err


def test_control_characters_from_a_file_never_reach_the_terminal(
    log_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (log_dir / "runs").mkdir(parents=True)
    (log_dir / "runs" / "2.log").write_bytes(
        "[t] INFO    app.x: \x1b[31mred\x9b\x07\tok\r\n".encode()
    )
    assert logs("show", "runs/2.log", "--no-numbers") == 0
    assert capsys.readouterr().out == "[t] INFO    app.x: \\x1b[31mred\\x9b\\x07\tok\n"


@pytest.mark.parametrize(
    ("argv", "end"),
    [
        (("runs/9.log",), 'reason="no such log file"'),
        (("../db/db.sqlite",), 'reason="no such log file"'),
        (("runs/2.log:5",), 'reason="runs/2.log has no line 5"'),
        ((f"runs/2.log:{sys.maxsize}",), f'reason="runs/2.log has no line {sys.maxsize}"'),
        (("runs/2.log", "--line", str(sys.maxsize)), "has no line"),
    ],
)
def test_a_missing_file_or_line_is_refused_with_exit_1(
    log_dir: Path, argv: tuple[str, ...], end: str
) -> None:
    write(log_dir, "runs/2.log", plain_lines(4))
    assert logs("show", *argv) == 1
    assert "logs show end outcome=refused" in server_log(log_dir)
    assert end in server_log(log_dir)


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (("runs/2.log:3", "--line", "3"), "give the line once"),
        (("runs/2.log", "--context", "2"), "--context needs --line"),
        (("runs/2.log:3", "--tail", "100"), "--tail reads the end"),
        (("runs/2.log", "--line", "0"), "a line is a whole number"),
        (("runs/2.log", "--line", "\u0663"), "a line is a whole number"),
        (("runs/2.log", "--line", str(sys.maxsize + 1)), "a line is a whole number"),
        ((f"runs/2.log:{sys.maxsize + 1}",), "a line is a whole number"),
        (("runs/2.log:9999999999999999999",), "a line is a whole number"),
        (("runs/2.log", "--tail", str(1024 * 1024 + 1)), "a tail is a whole number"),
    ],
)
def test_a_line_asked_for_twice_or_options_that_clash_are_usage_errors(
    argv: tuple[str, ...], message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as stopped:
        logs("show", *argv)
    assert stopped.value.code == 2
    assert message in capsys.readouterr().err


def test_show_reads_the_logs_when_the_database_cannot_be_opened(
    tmp_path: Path, log_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "db").mkdir()
    (tmp_path / "db" / "db.sqlite").write_bytes(b"not a database at all, just bytes" * 10)
    write(log_dir, "runs/2.log", "[t] INFO    app.x: still readable\n")
    assert logs("show", "runs/2.log") == 0
    captured = capsys.readouterr()
    assert shown(captured.out) == [("     1", 1, "[t] INFO    app.x: still readable")]
    assert "stored settings not read" in captured.err


def scripted(*steps: Callable[[], None]) -> Callable[[float], None]:
    """A sleep that runs the next step each time it is called."""
    queue = list(steps)

    def sleep(seconds: float) -> None:
        assert seconds == 1.0
        queue.pop(0)()

    return sleep


def test_follow_prints_new_lines_survives_rotation_and_ctrl_c_exits_130(
    log_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    current = write(log_dir, "runs/7.log", "[t] INFO    app.x: a\n[t] INFO    app.x: b\n")

    def append() -> None:
        with current.open("a", encoding="utf-8") as file:
            file.write("[t] INFO    app.x: c\n[t] INFO    app.x: unfin")

    def finish() -> None:
        with current.open("a", encoding="utf-8") as file:
            file.write("ished\n")

    def rotate() -> None:
        current.rename(log_dir / "runs" / "7.log.1")

    def recreate() -> None:
        current.write_text("[t] INFO    app.x: new\n", encoding="utf-8")

    def interrupt() -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(
        "app.cli.logs.sleep", scripted(append, finish, rotate, recreate, lambda: None, interrupt)
    )
    assert logs("follow", "runs/7.log") == 130
    captured = capsys.readouterr()
    assert shown(captured.out) == [
        (f"{n:>6}", n, f"[t] INFO    app.x: {text}")
        for n, text in ((1, "a"), (2, "b"), (3, "c"), (4, "unfinished"), (1, "new"))
    ]
    assert captured.err.count("runs/7.log was rotated") == 1
    assert re.search(
        r"logs follow end outcome=stopped duration_ms=[0-9]+ reason=interrupted",
        server_log(log_dir),
    )


def test_follow_defaults_to_server_log_and_refuses_a_missing_file(
    log_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def interrupt(_seconds: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr("app.cli.logs.sleep", interrupt)
    assert logs("follow") == 130
    assert "logs follow start path=server.log" in capsys.readouterr().out
    assert logs("follow", "runs/9.log") == 1
    assert "logs follow end outcome=refused" in server_log(log_dir)


def test_bundle_writes_an_owner_only_zip_named_by_the_time_in_utc(
    tmp_path: Path,
    log_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("NHENTAI_API_KEY", SENTINEL_CONFIGURED)
    prepare_database(tmp_path / "db" / "db.sqlite").dispose()
    write(log_dir, "runs/3.log", f"[t] INFO    app.x: {SENTINEL_TEXT}\n")
    assert logs("bundle", "--include", "runs/3.log") == 0
    (out,) = tmp_path.glob("boxspring-logs-*.zip")
    assert re.fullmatch(r"boxspring-logs-[0-9]{8}T[0-9]{6}Z\.zip", out.name)
    if os.name == "posix":
        assert stat.S_IMODE(out.stat().st_mode) == 0o600
    with zipfile.ZipFile(out) as archive:
        assert archive.namelist() == ["server.log", "runs/3.log", "summary.txt"]
        summary = archive.read("summary.txt").decode()
        assert b"SENTINEL" not in archive.read("runs/3.log")
    assert "accounts: 0\n" in summary
    assert "stored settings: read\n" in summary
    assert "api key set: yes\n" in summary
    assert str(tmp_path) not in summary
    printed = capsys.readouterr().out
    assert f"wrote {out.name}" in printed
    assert "not hidden" not in printed


def test_bundle_adds_security_log_only_with_its_option(tmp_path: Path) -> None:
    assert logs("bundle", "--out", "plain.zip") == 0
    assert logs("bundle", "--out", "with.zip", "--include-security") == 0
    with zipfile.ZipFile(tmp_path / "plain.zip") as plain:
        assert "security.log" not in plain.namelist()
    with zipfile.ZipFile(tmp_path / "with.zip") as both:
        assert "security.log" in both.namelist()


@pytest.mark.parametrize(
    ("argv", "reason"),
    [
        (("--out", "log/out.zip"), "inside the log folder"),
        (("--out", "taken.zip"), "already exists"),
        (("--out", "loop/new.zip"), "symlink loop"),
        (("--out", "new.zip", "--include", "security.log"), "--include-security"),
        (("--out", "new.zip", "--include", "runs/9.log"), "no such log file"),
    ],
)
def test_a_refused_bundle_exits_1_and_writes_nothing(
    tmp_path: Path, log_dir: Path, argv: tuple[str, ...], reason: str
) -> None:
    (tmp_path / "taken.zip").write_bytes(b"keep")
    (tmp_path / "loop").symlink_to(tmp_path / "loop")
    assert logs("bundle", *argv) == 1
    assert (tmp_path / "taken.zip").read_bytes() == b"keep"
    assert not (tmp_path / "new.zip").exists()
    assert not (log_dir / "out.zip").exists()
    assert "logs bundle end outcome=refused" in server_log(log_dir)
    assert reason in server_log(log_dir)


def test_a_log_folder_that_cannot_be_read_exits_2(
    tmp_path: Path, log_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_args: object, **_kwargs: object) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr("app.services.logs.reader.list_files", broken)
    assert logs("list") == 2
    assert "logs list end outcome=failed" in server_log(log_dir)
    assert "error_type=PermissionError" in server_log(log_dir)


def test_an_unexpected_error_exits_3_with_its_traceback(
    log_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_args: object, **_kwargs: object) -> None:
        raise ZeroDivisionError("boom")

    monkeypatch.setattr("app.services.logs.reader.list_files", broken)
    assert logs("list") == 3
    text = server_log(log_dir)
    assert "logs list failed error_type=ZeroDivisionError" in text
    assert "\tTraceback" in text
    assert "logs list end outcome=failed" in text


def test_invalid_settings_exit_2_with_a_start_and_an_end_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("LIBRARY_SPLIT", "many")
    assert logs("list") == 2
    err = capsys.readouterr().err
    assert "logs list start" in err
    assert "logs list end outcome=failed" in err


def test_a_bundle_without_the_database_says_what_it_could_not_know(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "db").mkdir()
    (tmp_path / "db" / "db.sqlite").write_bytes(b"not a database at all, just bytes" * 10)
    assert logs("bundle", "--out", "b.zip") == 0
    out = capsys.readouterr().out
    assert "an API key stored there was not hidden" in out
    with zipfile.ZipFile(tmp_path / "b.zip") as archive:
        summary = archive.read("summary.txt").decode()
    assert "stored settings: not read;" in summary
    assert "api key set: unknown\n" in summary
    assert "accounts: unknown\n" in summary


@pytest.mark.parametrize("kind", ["missing", *BEHIND_KINDS, "current"])
def test_logs_open_only_a_current_database_and_never_change_one(
    tmp_path: Path, log_dir: Path, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    path = tmp_path / "db" / "db.sqlite"
    if kind == "current":
        assert cli.main(["token", "list"]) == 0  # as a server leaves it: seeded settings too
    elif kind != "missing":
        build_db_behind(path, kind)
    before = path.read_bytes() if path.exists() else None
    write(log_dir, "server.log", "[t] INFO    app.x: line\n")
    assert logs("list") == 0
    assert logs("bundle", "--out", "b.zip") == 0
    assert (path.read_bytes() if path.exists() else None) == before
    if kind == "missing":
        assert not (tmp_path / "db").exists()
    with zipfile.ZipFile(tmp_path / "b.zip") as archive:
        summary = archive.read("summary.txt").decode()
    read = "read" if kind == "current" else "not read; "
    assert summary.startswith(f"stored settings: {read}")
    assert ("database was not read" in capsys.readouterr().out) is (kind != "current")
