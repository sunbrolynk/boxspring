# Standard library
import io
import os
import socket
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Any

# Third party
import httpx
import pytest

# Internal
from app.api.middleware import Guard, HostCheck
from app.cli import main as cli
from app.cli import runs, serve
from app.core.config import (
    IGNORED_KEYS,
    LOOPBACK_NAMES,
    SETTING_KEYS,
    SecretStr,
    load_settings,
)
from app.core.instance import LOCKED_MESSAGE, InstanceLockedError, instance_lock
from app.db.adopt import prepare_database
from app.services.nhentai.client import NhentaiClient
from app.services.settings import SettingsService
from tests.conftest import API_KEY, FakeClock, json_response, rows
from tests.core.test_instance import held_elsewhere
from tests.support import Nhentai, TestClient, restored_logging, settings_for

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

    monkeypatch.setattr("app.cli.runs.NhentaiClient", client)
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
    prepare_database(database).dispose()
    with held_elsewhere(database):
        assert cli.main(["metadata", "--ids", "300000"]) == 0
    assert rows(database, "SELECT id FROM Hentai") == [(300000,)]
    assert rows(database, "SELECT count(*) FROM app_run") == [(0,)]


def test_a_download_takes_the_lock_for_the_run_and_frees_it_after(
    api: Nhentai, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "db" / "db.sqlite"
    held: list[bool] = []
    real = runs.execute

    def execute(*args: Any, **kwargs: Any) -> Any:
        try:
            with instance_lock(database):
                held.append(False)
        except InstanceLockedError:
            held.append(True)
        return real(*args, **kwargs)

    monkeypatch.setattr(runs, "execute", execute)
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


class FakeServer:
    """Stands in for uvicorn.Server: records how it was set up and what it listened on."""

    def __init__(self, config: Any) -> None:
        self.config = config
        self.started = False
        self.listening: tuple[Any, ...] = ()
        self.lock_held: bool | None = None

    def run(self, sockets: list[socket.socket]) -> None:
        self.listening = sockets[0].getsockname()
        try:
            with instance_lock(Path(os.environ["DATABASE_PATH"])):
                self.lock_held = False
        except InstanceLockedError:
            self.lock_held = True
        self.started = True


@pytest.fixture
def servers(monkeypatch: pytest.MonkeyPatch) -> list[FakeServer]:
    built: list[FakeServer] = []

    def build(config: Any) -> FakeServer:
        built.append(FakeServer(config))
        return built[-1]

    monkeypatch.setattr("app.cli.serve.uvicorn.Server", build)
    return built


def free_port(host: str) -> int:
    family = socket.AF_INET6 if host == "::1" else socket.AF_INET
    with socket.create_server((host, 0), family=family) as probe:
        return int(probe.getsockname()[1])


PLAIN_HTTP = "serves plain HTTP beyond this computer: passwords and cookies can be read"
BYPASS = "serves plain HTTP beyond this computer: clients on the network can bypass the proxy"
ANY_HOST = "any host name is accepted"
PROXY_REFUSED = "but a loopback one are refused until ALLOWED_HOSTS names the host"


@pytest.fixture
def binds(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, int]]:
    """Records what serve asks to listen on and listens on a free loopback port instead."""
    asked: list[tuple[Any, int]] = []
    real = socket.create_server

    def bind(address: Any, *, family: int) -> socket.socket:
        asked.append((address, family))
        return real(("127.0.0.1", 0))

    monkeypatch.setattr("app.cli.serve.socket.create_server", bind)
    return asked


def app_options(server: FakeServer) -> tuple[Any, Any]:
    """The Host names and the trusted proxies of the app serve hands uvicorn."""
    options = {entry.cls: entry.kwargs for entry in server.config.app.user_middleware}
    return options[HostCheck]["allowed_hosts"], options[Guard]["trusted_proxies"]


@pytest.mark.parametrize(
    ("host", "family", "bind"),
    [
        ("0.0.0.0", socket.AF_INET, "0.0.0.0:8000"),
        ("192.168.1.5", socket.AF_INET, "192.168.1.5:8000"),
        ("::", socket.AF_INET6, "[::]:8000"),
        ("example.com", socket.AF_INET, "example.com:8000"),
    ],
)
def test_serve_listens_beyond_this_computer_and_warns_about_plain_http_and_any_host(
    host: str,
    family: int,
    bind: str,
    monkeypatch: pytest.MonkeyPatch,
    servers: list[FakeServer],
    binds: list[tuple[Any, int]],
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("HOST", host)
    assert cli.main(["serve"]) == 0
    assert binds == [((host, 8000), family)]
    [server] = servers
    assert (server.config.proxy_headers, server.config.forwarded_allow_ips) == (False, [])
    assert app_options(server) == (["*"], ())
    text = server_log(tmp_path)
    assert text.count(PLAIN_HTTP) == 1 and text.count(ANY_HOST) == 1
    assert BYPASS not in text and PROXY_REFUSED not in text
    assert f"server hosts bind={bind} allowed=* trusted_proxies=none" in text


def test_serve_behind_a_trusted_proxy_reads_its_headers_and_warns_only_about_a_bypass(
    monkeypatch: pytest.MonkeyPatch,
    servers: list[FakeServer],
    binds: list[tuple[Any, int]],
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "*")
    monkeypatch.setenv("HOST", "0.0.0.0")
    monkeypatch.setenv("TRUSTED_PROXIES", "10.0.0.2")
    monkeypatch.setenv("ALLOWED_HOSTS", "archive.example")
    assert cli.main(["serve"]) == 0
    [server] = servers
    assert server.config.proxy_headers is True
    assert server.config.forwarded_allow_ips == ["10.0.0.2/32"]
    assert app_options(server) == ([*LOOPBACK_NAMES, "archive.example"], ("10.0.0.2/32",))
    text = server_log(tmp_path)
    assert PLAIN_HTTP not in text and ANY_HOST not in text and PROXY_REFUSED not in text
    assert text.count("HOST=0.0.0.0 " + BYPASS) == 1
    allowed = "127.0.0.1,[::1],localhost,archive.example"
    assert f"server hosts bind=0.0.0.0:8000 allowed={allowed} trusted_proxies=10.0.0.2/32" in text


def test_a_loopback_host_behind_a_proxy_with_no_allowed_hosts_answers_loopback_only_and_warns(
    monkeypatch: pytest.MonkeyPatch,
    servers: list[FakeServer],
    binds: list[tuple[Any, int]],
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("TRUSTED_PROXIES", "127.0.0.1")
    assert cli.main(["serve"]) == 0
    [server] = servers
    assert app_options(server) == (list(LOOPBACK_NAMES), ("127.0.0.1/32",))
    text = server_log(tmp_path)
    assert text.count(PROXY_REFUSED) == 1
    assert PLAIN_HTTP not in text and BYPASS not in text and ANY_HOST not in text


SENTINEL_SETTING = "sentinel-api-key-8b2f41"
SENTINEL_COOKIE = "sentinel-cookie-5e7a90"


@pytest.mark.parametrize(
    ("proxies", "shown", "allowed", "warnings"),
    [
        ("", "none", "*", (PLAIN_HTTP, ANY_HOST)),
        ("10.0.0.2", "10.0.0.2/32", "127.0.0.1,[::1],localhost", (BYPASS, PROXY_REFUSED)),
    ],
    ids=["direct", "proxied"],
)
def test_the_exposure_lines_name_the_host_but_never_a_secret(
    proxies: str,
    shown: str,
    allowed: str,
    warnings: tuple[str, str],
    monkeypatch: pytest.MonkeyPatch,
    servers: list[FakeServer],
    binds: list[tuple[Any, int]],
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("HOST", "0.0.0.0")
    monkeypatch.setenv("TRUSTED_PROXIES", proxies)
    monkeypatch.setenv("NHENTAI_API_KEY", SENTINEL_SETTING)
    (tmp_path / "config").mkdir()
    config = f'COOKIE = "{SENTINEL_COOKIE}"\nPORT = 8123\n'
    (tmp_path / "config" / ".env").write_text(config, encoding="utf-8")
    assert cli.main(["serve"]) == 0
    assert binds == [(("0.0.0.0", 8123), socket.AF_INET)]  # the file holding the cookie was read
    text = server_log(tmp_path)
    assert [w for w in (PLAIN_HTTP, BYPASS, ANY_HOST, PROXY_REFUSED) if w in text] == list(warnings)
    assert "HOST=0.0.0.0 serves plain HTTP" in text
    assert f"server hosts bind=0.0.0.0:8123 allowed={allowed} trusted_proxies={shown}" in text
    code = (tmp_path / "db" / "setup-code.txt").read_text(encoding="ascii").strip()
    for secret in (SENTINEL_SETTING, SENTINEL_COOKIE, code):
        assert secret not in text


def test_an_ipv6_host_listens_on_ipv6_only() -> None:
    loaded = load_settings({"HOST": "::1"}, Path("absent.toml"))
    with serve._bind(replace(loaded, port=0)) as listener:
        assert listener.family == socket.AF_INET6
        assert listener.getsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY) == 1


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost"])
def test_serve_runs_uvicorn_plainly_on_a_loopback_host(
    host: str, monkeypatch: pytest.MonkeyPatch, servers: list[FakeServer], tmp_path: Path
) -> None:
    port = free_port("::1" if host == "::1" else "127.0.0.1")
    monkeypatch.setenv("HOST", host)
    monkeypatch.setenv("PORT", str(port))
    assert cli.main(["serve"]) == 0
    [server] = servers
    config = server.config
    assert (config.workers, config.log_config, config.access_log) == (1, None, False)
    assert (config.proxy_headers, config.server_header) == (False, False)
    assert config.forwarded_allow_ips == []
    assert app_options(server) == (list(LOOPBACK_NAMES), ())
    assert server.listening[1] == port
    assert server.listening[0] == ("::1" if host == "::1" else "127.0.0.1")
    with instance_lock(tmp_path / "db" / "db.sqlite"):
        pass  # released once uvicorn returns
    text = server_log(tmp_path)
    assert text.count("server start version=") == 1 and text.count("server stop") == 1
    assert PLAIN_HTTP not in text and ANY_HOST not in text and PROXY_REFUSED not in text
    bind = f"[{host}]:{port}" if host == "::1" else f"{host}:{port}"
    assert (
        f"server hosts bind={bind} allowed=127.0.0.1,[::1],localhost trusted_proxies=none" in text
    )


def test_serve_holds_the_lock_while_uvicorn_runs(
    monkeypatch: pytest.MonkeyPatch, servers: list[FakeServer]
) -> None:
    monkeypatch.setenv("PORT", str(free_port("127.0.0.1")))
    assert cli.main(["serve"]) == 0
    assert servers[0].lock_held is True


def test_serve_with_the_port_taken_exits_2_before_the_app_starts(
    monkeypatch: pytest.MonkeyPatch, servers: list[FakeServer], tmp_path: Path
) -> None:
    with socket.create_server(("127.0.0.1", 0)) as taken:
        monkeypatch.setenv("PORT", str(taken.getsockname()[1]))
        assert cli.main(["serve"]) == 2
    assert servers == []
    assert server_log(tmp_path).count("server start failed error_type=OSError") == 1


def test_serve_with_the_lock_held_elsewhere_exits_2(
    tmp_path: Path, servers: list[FakeServer]
) -> None:
    with held_elsewhere(tmp_path / "db" / "db.sqlite"):
        assert cli.main(["serve"]) == 2
    assert servers == []
    assert f"server start failed error_type=InstanceLockedError error={LOCKED_MESSAGE}" in (
        server_log(tmp_path)
    )


def test_serve_with_a_bad_stored_setting_exits_2(
    tmp_path: Path, servers: list[FakeServer], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PORT", str(free_port("127.0.0.1")))
    assert cli.main(["serve"]) == 0
    with closing(sqlite3.connect(tmp_path / "db" / "db.sqlite")) as connection, connection:
        connection.execute("UPDATE app_setting SET value = '0' WHERE key = 'DOWNLOAD_WORKERS'")
    assert cli.main(["serve"]) == 2
    assert len(servers) == 1
    text = server_log(tmp_path)
    assert "server start failed error_type=ConfigError error=DOWNLOAD_WORKERS" in text


SENTINEL = "sentinel-term-4e2b"


@pytest.mark.parametrize("term", ["", f"{SENTINEL}\udcff"], ids=["empty", "not-utf8"])
def test_a_search_term_no_run_could_use_exits_2_without_echoing_it(
    api: Nhentai, capsys: pytest.CaptureFixture[str], term: str
) -> None:
    with pytest.raises(SystemExit) as stopped:
        cli.main(["metadata", "--tags", "tag:a", term])
    assert stopped.value.code == 2
    err = capsys.readouterr().err
    assert "argument --tags:" in err
    assert SENTINEL not in err
    assert api.requests == []


Setup = Callable[[Path, pytest.MonkeyPatch], object]


def corrupt_database(root: Path, _monkeypatch: pytest.MonkeyPatch) -> None:
    (root / "db").mkdir(exist_ok=True)
    (root / "db" / "db.sqlite").write_bytes(b"not a database " * 100)


def bad_stored_setting(root: Path, _monkeypatch: pytest.MonkeyPatch) -> None:
    engine = prepare_database(root / "db" / "db.sqlite")
    try:
        SettingsService(engine, env={}).load(settings_for(root))
    finally:
        engine.dispose()
    with closing(sqlite3.connect(root / "db" / "db.sqlite")) as connection, connection:
        connection.execute("UPDATE app_setting SET value = 'null' WHERE key = 'DOWNLOAD_WORKERS'")


def unwritable_log_folder(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (root / "file").write_text("in the way", encoding="utf-8")
    monkeypatch.setenv("LOG_PATH", str(root / "file" / "log"))


def invalid_settings(_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOWNLOAD_WORKERS", "0")


def raising(error: BaseException) -> Setup:
    def setup(_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        def prepare(_path: Path) -> None:
            raise error

        monkeypatch.setattr("app.cli.shared.prepare_database", prepare)
        monkeypatch.setattr("app.db.adopt.prepare_database", prepare)

    return setup


CLI_SETUPS: list[tuple[str, Setup, int, str]] = [
    ("corrupt-db", corrupt_database, 2, "failed"),
    ("stored-setting", bad_stored_setting, 2, "failed"),
    ("log-folder", unwritable_log_folder, 2, "failed"),
    ("settings", invalid_settings, 2, "failed"),
    ("ctrl-c", raising(KeyboardInterrupt()), 130, "cancelled"),
    ("unexpected", raising(RuntimeError("bug")), 3, "crashed"),
]


@pytest.mark.parametrize("kind", ["metadata", "download"])
@pytest.mark.parametrize(
    ("setup", "code", "word"), [c[1:] for c in CLI_SETUPS], ids=[c[0] for c in CLI_SETUPS]
)
def test_a_run_that_fails_in_setup_logs_one_start_and_one_done_line(
    api: Nhentai,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    kind: str,
    setup: Setup,
    code: int,
    word: str,
) -> None:
    setup(tmp_path, monkeypatch)
    capsys.readouterr()
    assert cli.main([kind, "--ids", "300000"]) == code
    err = capsys.readouterr().err
    assert err.count(f"{kind} run start") == 1
    assert err.count(f"{kind} run done") == 1
    assert f"outcome={word}" in err
    assert api.requests == []


def test_a_download_refused_by_the_lock_logs_one_start_and_one_done_line(
    api: Nhentai, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with held_elsewhere(tmp_path / "db" / "db.sqlite"):
        assert cli.main(["download", "--ids", "300000"]) == 2
    err = capsys.readouterr().err
    assert err.count("download run start") == 1 and err.count("download run done") == 1


class LifespanServer(FakeServer):
    """Runs the app's lifespan as uvicorn would, exiting as uvicorn does when it fails."""

    def run(self, sockets: list[socket.socket]) -> None:
        try:
            with TestClient(self.config.app, base_url="http://127.0.0.1"):
                self.started = True
        except Exception:
            raise SystemExit(3) from None


def lifespan_fails(_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(_engine: object) -> None:
        raise RuntimeError("lifespan broke")

    monkeypatch.setattr("app.main.recover_runs", broken)
    monkeypatch.setattr("app.cli.serve.uvicorn.Server", LifespanServer)


def any_host_pattern(_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALLOWED_HOSTS", "*")


SERVE_SETUPS: list[tuple[str, Setup, int, str]] = [
    ("allowed-hosts", any_host_pattern, 2, "ConfigError error=ALLOWED_HOSTS cannot be *"),
    ("settings", invalid_settings, 2, "ConfigError"),
    ("log-folder", unwritable_log_folder, 2, "PermissionError|NotADirectoryError|FileExistsError"),
    ("corrupt-db", corrupt_database, 2, "DatabaseError"),
    ("stored-setting", bad_stored_setting, 2, "ConfigError"),
    ("lifespan", lifespan_fails, 3, "RuntimeError error=lifespan broke"),
]


@pytest.mark.parametrize(
    ("setup", "code", "error"), [c[1:] for c in SERVE_SETUPS], ids=[c[0] for c in SERVE_SETUPS]
)
def test_a_server_that_fails_to_start_logs_one_start_and_one_failure(
    servers: list[FakeServer],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    setup: Setup,
    code: int,
    error: str,
) -> None:
    monkeypatch.setenv("PORT", str(free_port("127.0.0.1")))
    setup(tmp_path, monkeypatch)
    capsys.readouterr()
    assert cli.main(["serve"]) == code
    err = capsys.readouterr().err
    assert err.count("server start version=") == 1
    assert err.count("server start failed") == 1
    assert "server stop" not in err and "run worker start" not in err
    [failure] = [line for line in err.splitlines() if "server start failed" in line]
    assert any(part in failure for part in error.split("|"))


def test_a_server_refused_by_the_lock_or_a_taken_port_logs_one_start_and_one_failure(
    servers: list[FakeServer],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with held_elsewhere(tmp_path / "db" / "db.sqlite"):
        assert cli.main(["serve"]) == 2
    with socket.create_server(("127.0.0.1", 0)) as taken:
        monkeypatch.setenv("PORT", str(taken.getsockname()[1]))
        assert cli.main(["serve"]) == 2
    err = capsys.readouterr().err
    assert err.count("server start version=") == 2
    assert err.count("server start failed") == 2
    assert "server stop" not in err and "run worker start" not in err
    assert servers == []


def test_a_server_that_stops_normally_logs_one_start_and_one_stop(
    servers: list[FakeServer], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PORT", str(free_port("127.0.0.1")))
    assert cli.main(["serve"]) == 0
    err = capsys.readouterr().err
    assert err.count("server start version=") == 1 and err.count("server stop") == 1
    assert "server start failed" not in err


def test_a_broken_pipe_on_the_summary_logs_no_second_start_or_done_line(
    api: Nhentai, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def closed_pipe(*_args: object, **_kwargs: object) -> None:
        raise BrokenPipeError(32, "Broken pipe")

    monkeypatch.setattr(runs, "print", closed_pipe, raising=False)
    with pytest.raises(BrokenPipeError):
        cli.main(["metadata", "--ids", "300000"])
    err = capsys.readouterr().err
    assert err.count("metadata run start") == 1
    assert err.count("metadata run done") == 1 and "outcome=finished" in err
    assert "crashed" not in err


def broken_create_app(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(**_kwargs: object) -> None:
        raise RuntimeError("app build broke")

    monkeypatch.setattr("app.cli.serve.create_app", broken)


def broken_settings_load(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(_self: object, _loaded: object) -> None:
        raise RuntimeError("settings load broke")

    monkeypatch.setattr(SettingsService, "load", broken)


@pytest.mark.parametrize("breaks", [broken_create_app, broken_settings_load])
def test_an_unexpected_error_in_serve_exits_3_with_one_failure_line_and_its_traceback(
    servers: list[FakeServer],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    breaks: Callable[[pytest.MonkeyPatch], None],
) -> None:
    monkeypatch.setenv("PORT", str(free_port("127.0.0.1")))
    breaks(monkeypatch)
    assert cli.main(["serve"]) == 3
    text = server_log(tmp_path)
    assert text.count("server start version=") == 1
    assert text.count("server start failed error_type=RuntimeError") == 1
    assert "Traceback (most recent call last)" in text
    assert "server stop" not in text and servers == []


def test_a_tag_run_from_the_command_line_reads_every_search_page(api: Nhentai) -> None:
    api.search = [300000]
    api.search_pages = 3
    assert cli.main(["metadata", "--tags", "tag:a"]) == 0
    assert api.paths == ["search", "search", "search", "galleries/300000"]
    assert [r.url.params["page"] for r in api.requests[:3]] == ["1", "2", "3"]


def setup_file(root: Path) -> Path:
    return root / "db" / "setup-code.txt"


def test_serve_without_an_account_writes_a_new_setup_code_each_start_and_logs_only_its_path(
    monkeypatch: pytest.MonkeyPatch, servers: list[FakeServer], tmp_path: Path
) -> None:
    monkeypatch.setenv("PORT", str(free_port("127.0.0.1")))
    assert cli.main(["serve"]) == 0
    first = setup_file(tmp_path).read_text(encoding="ascii").strip()
    assert cli.main(["serve"]) == 0
    second = setup_file(tmp_path).read_text(encoding="ascii").strip()
    assert first != second and len(second) == 20
    assert oct(setup_file(tmp_path).stat().st_mode & 0o777) == "0o600"
    text = server_log(tmp_path)
    assert text.count(f"setup code written path={setup_file(tmp_path)}") == 2
    assert first not in text and second not in text


def test_serve_with_an_account_removes_a_stale_setup_code(
    monkeypatch: pytest.MonkeyPatch, servers: list[FakeServer], tmp_path: Path
) -> None:
    monkeypatch.setenv("PORT", str(free_port("127.0.0.1")))
    monkeypatch.setattr("sys.stdin", io.StringIO("a long enough passphrase 1\n"))
    assert cli.main(["serve"]) == 0
    assert setup_file(tmp_path).exists()
    assert cli.main(["user", "create", "owner", "--password-stdin"]) == 0
    assert cli.main(["serve"]) == 0
    assert not setup_file(tmp_path).exists()


def test_serve_refuses_a_symlink_where_the_setup_code_goes_with_exit_2(
    monkeypatch: pytest.MonkeyPatch, servers: list[FakeServer], tmp_path: Path
) -> None:
    monkeypatch.setenv("PORT", str(free_port("127.0.0.1")))
    target = tmp_path / "target.txt"
    target.write_text("keep me\n", encoding="ascii")
    prepare_database(tmp_path / "db" / "db.sqlite").dispose()
    setup_file(tmp_path).symlink_to(target)
    assert cli.main(["serve"]) == 2
    assert servers == []
    assert target.read_text(encoding="ascii") == "keep me\n"
    assert setup_file(tmp_path).is_symlink()
    assert "server start failed error_type=FileExistsError" in server_log(tmp_path)
