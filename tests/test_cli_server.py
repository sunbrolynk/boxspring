# Standard library
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

# Third party
import httpx
import pytest

# Internal
from app import cli
from app.core.config import IGNORED_KEYS, SETTING_KEYS, SecretStr
from app.core.instance import LOCKED_MESSAGE, instance_lock
from app.services.nhentai.client import NhentaiClient
from tests.conftest import API_KEY, FakeClock, json_response, rows
from tests.core.test_instance import held_elsewhere
from tests.support import Nhentai, restored_logging

KEYED_GAP, ANONYMOUS_GAP = 60 / 45, 60 / 20


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.chdir(tmp_path)
    for key in (*SETTING_KEYS, *IGNORED_KEYS):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "db" / "db.sqlite"))
    monkeypatch.setenv("LIBRARY_PATH", str(tmp_path / "library"))
    monkeypatch.setenv("LOG_PATH", str(tmp_path / "log"))
    monkeypatch.setenv("DONTDOWNLOADME_FILEPATH", str(tmp_path / "dontdownloadme.txt"))
    with restored_logging():
        yield


def server_log(root: Path) -> str:
    return (root / "log" / "server.log").read_text(encoding="utf-8")


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch, clock: FakeClock) -> Nhentai:
    fake = Nhentai()

    def client(api_key: SecretStr | None) -> NhentaiClient:
        return NhentaiClient(
            api_key, transport=httpx.MockTransport(fake), clock=clock, sleep=clock.sleep
        )

    monkeypatch.setattr("app.cli.NhentaiClient", client)
    return fake


def test_a_set_key_is_checked_once_with_get_user_before_any_gallery(
    api: Nhentai, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NHENTAI_API_KEY", API_KEY)
    assert cli.main(["metadata", "--ids", "300000", "500000"]) == 0
    assert api.paths == ["user", "galleries/300000", "galleries/500000"]


def test_without_a_key_get_user_is_never_asked(api: Nhentai) -> None:
    assert cli.main(["metadata", "--ids", "300000"]) == 0
    assert api.paths == ["galleries/300000"]


@pytest.mark.parametrize(
    ("answer", "gap"),
    [
        (lambda: json_response({"id": 1}), KEYED_GAP),
        (lambda: json_response({"detail": "Invalid API key"}, 401), ANONYMOUS_GAP),
        (lambda: json_response({"detail": "down"}, 503), ANONYMOUS_GAP),
    ],
    ids=["valid", "rejected", "unverified"],
)
def test_the_command_line_paces_with_the_keyed_rate_only_after_the_key_checks_out(
    api: Nhentai, clock: FakeClock, monkeypatch: pytest.MonkeyPatch, answer: Any, gap: float
) -> None:
    monkeypatch.setenv("NHENTAI_API_KEY", API_KEY)
    monkeypatch.setattr("app.services.nhentai.client.SERVER_ERROR_BACKOFF", ())
    api.user = answer
    cli.main(["metadata", "--ids", "300000", "500000"])
    # GET /user went out before the check, at the anonymous rate.
    assert clock.sleeps[-2:] == [ANONYMOUS_GAP, pytest.approx(gap)]


def test_a_download_while_another_process_holds_the_lock_exits_2_untouched(
    api: Nhentai, tmp_path: Path
) -> None:
    database = tmp_path / "db" / "db.sqlite"
    with held_elsewhere(database):
        assert cli.main(["download", "--ids", "300000"]) == 2
    assert not database.exists()
    assert api.requests == []
    assert LOCKED_MESSAGE in server_log(tmp_path)


def test_a_download_with_the_database_already_there_leaves_it_byte_identical(
    api: Nhentai, tmp_path: Path
) -> None:
    assert cli.main(["metadata", "--ids", "300000"]) == 0
    database = tmp_path / "db" / "db.sqlite"
    before = database.read_bytes()
    api.requests.clear()
    with held_elsewhere(database):
        assert cli.main(["download", "--ids", "500000"]) == 2
    assert database.read_bytes() == before
    assert api.requests == []


def test_a_metadata_run_goes_ahead_beside_a_lock_holder_and_records_no_run(
    api: Nhentai, tmp_path: Path
) -> None:
    database = tmp_path / "db" / "db.sqlite"
    with held_elsewhere(database):
        assert cli.main(["metadata", "--ids", "300000"]) == 0
    assert rows(database, "SELECT id FROM Hentai") == [(300000,)]
    assert rows(database, "SELECT count(*) FROM app_run") == [(0,)]


def test_a_download_takes_the_lock_for_the_run_and_frees_it_after(
    api: Nhentai, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "db" / "db.sqlite"
    held: list[bool] = []
    real = cli.execute  # type: ignore[attr-defined]

    def execute(*args: Any, **kwargs: Any) -> Any:
        try:
            with instance_lock(database):
                held.append(False)
        except Exception:
            held.append(True)
        return real(*args, **kwargs)

    monkeypatch.setattr(cli, "execute", execute)
    assert cli.main(["download", "--ids", "999999"]) == 0
    assert held == [True]
    with instance_lock(database):
        pass
    status = "SELECT trigger, status FROM app_run"
    assert rows(database, status) == [("cli", "succeeded")]


def test_a_download_writes_its_own_run_log_with_one_start_and_one_done_line(
    api: Nhentai, tmp_path: Path
) -> None:
    assert cli.main(["download", "--ids", "999999"]) == 0
    text = (tmp_path / "log" / "runs" / "1.log").read_text(encoding="utf-8")
    assert text.count("download run start") == 1
    assert text.count("download run done") == 1
    assert all(" run=1: " in line for line in text.splitlines())


def test_an_unwritable_log_folder_exits_2_before_any_request(
    api: Nhentai,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "file").write_text("in the way", encoding="utf-8")
    monkeypatch.setenv("LOG_PATH", str(tmp_path / "file" / "log"))
    assert cli.main(["metadata", "--ids", "300000"]) == 2
    assert api.requests == []
    assert "log folder not writable" in capsys.readouterr().err
    assert not (tmp_path / "db").exists()


@pytest.fixture
def uvicorn_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, dict[str, Any]]]:
    calls: list[tuple[Any, dict[str, Any]]] = []
    monkeypatch.setattr("app.cli.uvicorn.run", lambda app, **kw: calls.append((app, kw)))
    return calls


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.5", "::", "example.com"])
def test_serve_refuses_a_host_beyond_this_computer_with_exit_2(
    host: str,
    monkeypatch: pytest.MonkeyPatch,
    uvicorn_calls: list[Any],
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("HOST", host)
    assert cli.main(["serve"]) == 2
    assert f"HOST={host} refused: the server has no login yet" in server_log(tmp_path)
    assert uvicorn_calls == []
    assert not (tmp_path / "db").exists()


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost"])
def test_serve_runs_uvicorn_plainly_on_a_loopback_host(
    host: str, monkeypatch: pytest.MonkeyPatch, uvicorn_calls: list[Any], tmp_path: Path
) -> None:
    monkeypatch.setenv("HOST", host)
    monkeypatch.setenv("PORT", "8123")
    assert cli.main(["serve"]) == 0
    [(_app, options)] = uvicorn_calls
    assert options == {
        "host": host,
        "port": 8123,
        "workers": 1,
        "log_config": None,
        "access_log": False,
        "proxy_headers": False,
        "server_header": False,
    }
    with instance_lock(tmp_path / "db" / "db.sqlite"):
        pass  # released once uvicorn returns


def test_serve_holds_the_lock_while_uvicorn_runs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    held: list[bool] = []

    def run(_app: Any, **_options: Any) -> None:
        try:
            with instance_lock(tmp_path / "db" / "db.sqlite"):
                held.append(False)
        except Exception:
            held.append(True)

    monkeypatch.setattr("app.cli.uvicorn.run", run)
    assert cli.main(["serve"]) == 0
    assert held == [True]


def test_serve_with_the_lock_held_elsewhere_exits_2(
    tmp_path: Path, uvicorn_calls: list[Any]
) -> None:
    with held_elsewhere(tmp_path / "db" / "db.sqlite"):
        assert cli.main(["serve"]) == 2
    assert uvicorn_calls == []
    assert f"server start failed error_type=InstanceLockedError error={LOCKED_MESSAGE}" in (
        server_log(tmp_path)
    )


def test_serve_with_a_bad_stored_setting_exits_2(tmp_path: Path, uvicorn_calls: list[Any]) -> None:
    assert cli.main(["serve"]) == 0
    with closing(sqlite3.connect(tmp_path / "db" / "db.sqlite")) as connection, connection:
        connection.execute("UPDATE app_setting SET value = '0' WHERE key = 'DOWNLOAD_WORKERS'")
    assert cli.main(["serve"]) == 2
    assert len(uvicorn_calls) == 1
    text = server_log(tmp_path)
    assert "settings invalid" in text and "DOWNLOAD_WORKERS" in text
