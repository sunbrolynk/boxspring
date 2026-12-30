# Standard library
from collections.abc import Iterator
from pathlib import Path

# Third party
import pytest

# Internal
from app.cli import main as cli
from app.core.config import IGNORED_KEYS, SETTING_KEYS
from app.core.instance import instance_lock
from app.services.library import index
from tests.conftest import rows
from tests.support import restored_logging

DB = Path("db") / "db.sqlite"


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.chdir(tmp_path)
    for key in (*SETTING_KEYS, *IGNORED_KEYS, "TZ"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / DB))
    monkeypatch.setenv("LIBRARY_PATH", str(tmp_path / "library"))
    monkeypatch.setenv("LOG_PATH", str(tmp_path / "log"))
    with restored_logging():
        yield


def scan() -> int:
    return cli.main(["library", "scan"])


def server_log(tmp_path: Path) -> str:
    return (tmp_path / "log" / "server.log").read_text(encoding="utf-8")


def test_a_scan_prints_and_logs_its_counts_and_exits_0(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "library" / "300000~300999").mkdir(parents=True)
    (tmp_path / "library" / "300000~300999" / "300001 a.cbz").write_bytes(b"x")
    (tmp_path / "library" / "500000 b.cbz").write_bytes(b"yy")
    assert scan() == 0
    assert capsys.readouterr().out == (
        "found 2, added 2, updated 0, unchanged 0, removed 0, duplicates 0, skipped 0\n"
    )
    assert rows(tmp_path / DB, "SELECT gallery_id, bytes FROM app_library_item ORDER BY 1") == [
        (300001, 1),
        (500000, 2),
    ]
    log = server_log(tmp_path)
    assert "library scan start" in log
    assert "library scan end outcome=success" in log
    assert "found=2 added=2" in log


def test_a_library_that_cannot_be_read_exits_2_with_one_failed_end_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert scan() == 2
    assert capsys.readouterr().out == ""
    log = server_log(tmp_path)
    assert log.count("library scan start") == 1
    assert log.count("library scan end outcome=failed") == 1
    assert "error_type=FileNotFoundError" in log


def test_a_scan_runs_beside_a_server_holding_the_lock(tmp_path: Path) -> None:
    (tmp_path / "library").mkdir()
    assert scan() == 0
    with instance_lock(tmp_path / DB):
        assert scan() == 0


def test_an_unexpected_error_exits_3_with_its_traceback_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_args: object) -> None:
        raise KeyError("surprise")

    monkeypatch.setattr("app.cli.library.scan_library", broken)
    assert scan() == 3
    log = server_log(tmp_path)
    assert "library scan failed error_type=KeyError" in log
    assert "Traceback" in log
    assert log.count("library scan end outcome=failed") == 1


def test_ctrl_c_exits_130_with_a_stopped_end_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "library").mkdir()

    def interrupted(*_args: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(index, "_prune", interrupted)
    assert scan() == 130
    assert server_log(tmp_path).count("library scan end outcome=stopped") == 1


def test_settings_that_cannot_load_exit_2_with_both_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("LIBRARY_SPLIT", "-1")
    assert scan() == 2
    err = capsys.readouterr().err
    assert err.count("library scan start") == 1
    assert err.count("library scan end outcome=failed") == 1


def test_the_command_needs_its_action() -> None:
    with pytest.raises(SystemExit) as stopped:
        cli.main(["library"])
    assert stopped.value.code == 2


def test_an_empty_library_with_indexed_galleries_exits_2_and_forgets_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "library").mkdir()
    cbz = tmp_path / "library" / "300000 a.cbz"
    cbz.write_bytes(b"x")
    assert scan() == 0
    cbz.unlink()
    capsys.readouterr()
    assert scan() == 2
    assert capsys.readouterr().out == ""
    log = server_log(tmp_path)
    assert "found no galleries in the library but 1 are indexed; is the drive mounted?" in log
    assert "error_type=ScanRefusedError" in log
    assert "found=0" in log.split("library scan end outcome=failed")[-1]
    assert rows(tmp_path / DB, "SELECT gallery_id FROM app_library_item") == [(300000,)]
