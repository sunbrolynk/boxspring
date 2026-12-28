# Standard library
import logging
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

# Third party
import httpx
import pytest
from sqlalchemy.exc import OperationalError

# Internal
from app import __version__
from app.api.middleware import MAX_BODY_BYTES
from app.core.instance import InstanceLockedError, instance_lock
from app.db.adopt import prepare_database
from app.main import create_app
from app.services.nhentai.client import ImageClient
from tests.conftest import FakeCdn, FakeClock, rows
from tests.support import (
    RUN_ROW,
    Nhentai,
    Server,
    TestClient,
    client_factory,
    restored_logging,
    serve,
    settings_for,
)

SECURITY = {
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
    "cache-control": "no-store",
}


def test_there_are_no_docs_pages_but_the_openapi_schema_is_served(server: Server) -> None:
    for path in ("/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"):
        assert server.http.get(path).status_code == 404
    schema = server.http.get("/api/v1/openapi.json")
    assert schema.status_code == 200
    assert "/api/v1/runs" in schema.json()["paths"]


@pytest.mark.parametrize(
    ("method", "path", "body", "status"),
    [
        ("GET", "/api/v1/health", None, 200),
        ("GET", "/api/v1/runs/999", None, 404),
        ("GET", "/nowhere", None, 404),
        ("POST", "/api/v1/runs", {"kind": "nope"}, 422),
        ("PATCH", "/api/v1/settings", {"DOWNLOAD_WORKERS": 0}, 422),
        ("POST", "/api/v1/runs/999/cancel", None, 404),
    ],
)
def test_every_answer_carries_the_security_headers(
    server: Server, method: str, path: str, body: object, status: int
) -> None:
    response = server.http.request(method, path, json=body)
    assert response.status_code == status
    assert {k: response.headers.get(k) for k in SECURITY} == SECURITY


def test_a_declared_body_over_the_cap_is_refused_before_it_is_read(server: Server) -> None:
    oversize = b"{" + b" " * MAX_BODY_BYTES + b"}"
    response = server.http.patch(
        "/api/v1/settings", content=oversize, headers={"content-type": "application/json"}
    )
    assert response.status_code == 413
    assert response.json() == {"detail": f"request body larger than {MAX_BODY_BYTES} bytes"}
    assert {k: response.headers.get(k) for k in SECURITY} == SECURITY
    unreadable = server.http.patch(
        "/api/v1/settings", content=b"{}", headers={"content-length": "abc"}
    )
    assert unreadable.status_code in (400, 413)


def test_a_chunked_body_over_the_cap_is_refused_by_the_bytes_that_arrive(server: Server) -> None:
    def chunks(total: int) -> Iterator[bytes]:
        yield b'{"DOWNLOAD_WORKERS": 2, "pad": "'
        sent = 34
        while sent < total:
            piece = min(64 * 1024, total - sent)
            yield b"x" * piece
            sent += piece
        yield b'"}'

    over = server.http.patch(
        "/api/v1/settings",
        content=chunks(MAX_BODY_BYTES + 10),
        headers={"content-type": "application/json"},
    )
    assert over.status_code == 413
    assert server.runtime.settings.current.download_workers == 5
    under = server.http.patch(
        "/api/v1/settings",
        content=chunks(MAX_BODY_BYTES - 100),
        headers={"content-type": "application/json"},
    )
    assert under.status_code == 422  # read in full, then refused for the unknown key only
    assert "pad cannot be changed here" in under.json()["detail"]


def test_health_answers_ok_with_the_version_and_nothing_else(server: Server) -> None:
    response = server.http.get("/api/v1/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": __version__}


class BrokenEngine:
    def connect(self) -> None:
        raise OperationalError("SELECT 1", {}, Exception("disk I/O error"))


def test_health_failing_many_times_logs_once_and_recovery_logs_once(
    server: Server, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    real = server.runtime.engine
    monkeypatch.setattr(server.runtime, "engine", BrokenEngine())
    for _ in range(5):
        response = server.http.get("/api/v1/health")
        assert response.status_code == 503
        assert response.json() == {"status": "unavailable"}
    monkeypatch.setattr(server.runtime, "engine", real)
    for _ in range(3):
        assert server.http.get("/api/v1/health").status_code == 200
    messages = [r.getMessage() for r in caplog.records if r.name == "app.services.runtime"]
    assert [m.split(" error_type")[0] for m in messages if "health" in m] == [
        "health check failed",
        "health check recovered",
    ]


def access_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "app.access"]


def test_the_access_log_is_off_by_default(server: Server, caplog: pytest.LogCaptureFixture) -> None:
    server.http.get("/api/v1/system")
    assert access_lines(caplog) == []


def test_the_access_log_when_on_has_no_query_string_and_skips_health(
    tmp_path: Path, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    with restored_logging(), serve(tmp_path, clock, access_log=True) as running:
        running.http.get("/api/v1/health?probe=1")
        running.http.get("/api/v1/runs?limit=5&token=secret-in-query")
    [line] = access_lines(caplog)
    assert line.startswith("request method=GET path=/api/v1/runs status=200 ms=")
    app_text = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("app"))
    assert "secret-in-query" not in app_text and "token" not in line


def test_system_shows_version_log_folder_uptime_and_key_state_only(server: Server) -> None:
    server.clock.now += 42
    assert server.http.get("/api/v1/system").json() == {
        "version": __version__,
        "log_dir": str(server.settings.log_path),
        "uptime_seconds": 42,
        "nhentai_key_state": "none",
    }


def test_without_an_engine_the_app_takes_the_lock_logs_and_releases_on_stop(
    tmp_path: Path, clock: FakeClock
) -> None:
    loaded = settings_for(tmp_path)
    api, cdn = Nhentai(), FakeCdn()
    app = create_app(
        loaded=loaded,
        client_factory=client_factory(api, clock),
        images=ImageClient(1, transport=httpx.MockTransport(cdn), clock=clock),
        clock=clock,
        sleep=clock.sleep,
        start_worker=False,
    )
    with restored_logging():
        with TestClient(app):
            with pytest.raises(InstanceLockedError), instance_lock(loaded.database_path):
                pass
            assert rows(loaded.database_path, "SELECT count(*) FROM app_setting")[0][0] > 0
        with instance_lock(loaded.database_path):
            pass
    text = (tmp_path / "log" / "server.log").read_text(encoding="utf-8")
    assert text.count(f"server start version={__version__}") == 1
    assert text.count("server stop") == 1
    assert api.requests == []


def test_a_held_lock_fails_the_start_with_one_failure_line(
    tmp_path: Path, clock: FakeClock
) -> None:
    loaded = settings_for(tmp_path)
    app = create_app(
        loaded=loaded,
        client_factory=client_factory(Nhentai(), clock),
        images=ImageClient(1, transport=httpx.MockTransport(FakeCdn()), clock=clock),
        start_worker=False,
    )
    with restored_logging(), instance_lock(loaded.database_path):
        with pytest.raises(InstanceLockedError), TestClient(app):
            pass
    text = (tmp_path / "log" / "server.log").read_text(encoding="utf-8")
    assert text.count("server start failed error_type=InstanceLockedError") == 1
    assert "server start version" not in text


def test_the_start_recovers_runs_a_dead_process_left_running_and_prunes(
    tmp_path: Path, clock: FakeClock
) -> None:
    loaded = settings_for(tmp_path)
    prepare_database(loaded.database_path).dispose()
    with closing(sqlite3.connect(loaded.database_path)) as connection, connection:
        connection.executemany(
            RUN_ROW,
            [
                ("api", "download", "running", "{}", "{}", "t", None, None, None),
                ("api", "download", "queued", "{}", "{}", "t", None, None, None),
                ("api", "download", "succeeded", "{}", "{}", "t", None, "2000-01-01", None),
            ],
        )
    with restored_logging(), serve(tmp_path, clock, HISTORY_KEEP_DAYS="1", HISTORY_KEEP_RUNS="0"):
        statuses = rows(loaded.database_path, "SELECT id, status FROM app_run ORDER BY id")
    assert statuses == [(1, "interrupted"), (2, "queued")]
