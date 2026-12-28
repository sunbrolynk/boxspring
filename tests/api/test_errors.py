# Standard library
import logging
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

# Third party
import pytest
from sqlalchemy.exc import OperationalError

# Internal
from app.core.logging import configure_logging
from app.services.runs import store
from tests.conftest import FakeClock
from tests.support import Server, restored_logging, serve

SENTINEL = "sentinel-key-6f1d2c9a"


@pytest.fixture
def logged_server(tmp_path: Path, clock: FakeClock) -> Iterator[Server]:
    """A server whose lines also go to log/server.log, as `serve` would set it up."""
    with restored_logging():
        configure_logging(True, tmp_path / "log")
        with serve(tmp_path, clock) as running:
            yield running


def walk(value: Any) -> Iterator[Any]:
    yield value
    if isinstance(value, dict):
        for item in value.values():
            yield from walk(item)
    elif isinstance(value, list):
        for item in value:
            yield from walk(item)


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("POST", "/api/v1/runs", {"kind": "download", "ids": [SENTINEL]}),
        ("POST", "/api/v1/runs", {"kind": SENTINEL, "ids": [1]}),
        ("POST", "/api/v1/runs", {"kind": "download", "tags": [{"x": SENTINEL}]}),
        ("PUT", "/api/v1/settings/nhentai-api-key", {"key": [SENTINEL]}),
        ("PUT", "/api/v1/settings/nhentai-api-key", {"key": {"k": SENTINEL}}),
        ("PATCH", "/api/v1/settings", [SENTINEL]),
    ],
)
def test_a_validation_error_names_where_and_why_but_never_echoes_the_input(
    logged_server: Server, method: str, path: str, body: object
) -> None:
    response = logged_server.http.request(method, path, json=body)
    assert response.status_code == 422
    assert SENTINEL not in response.text
    detail = response.json()["detail"]
    assert detail and all(set(item) == {"loc", "msg", "type"} for item in detail)
    assert not any(isinstance(v, dict) and ("input" in v or "ctx" in v) for v in walk(detail))


def test_malformed_json_is_a_422_without_the_text_sent(logged_server: Server) -> None:
    response = logged_server.http.post(
        "/api/v1/runs",
        content=f'{{"kind": "download", "ids": ["{SENTINEL}"'.encode(),
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 422
    assert SENTINEL not in response.text and "ctx" not in response.text


def every_column_text(database: Path) -> list[str]:
    """Every value in every table, except the stored API key's own row."""
    found: list[str] = []
    with closing(sqlite3.connect(database)) as connection:
        tables = [
            name
            for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        ]
        for table in tables:
            query = f"SELECT * FROM {table}"
            if table == "app_setting":
                query += " WHERE key != 'NHENTAI_API_KEY'"
            found.extend(repr(row) for row in connection.execute(query))
    return found


def test_the_api_key_shows_up_nowhere_but_its_own_setting_row(
    logged_server: Server, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    server = logged_server
    answers: list[str] = []

    def send(method: str, path: str, body: object = None, **options: Any) -> None:
        response = server.http.request(method, path, json=body, **options)
        answers.append(response.text + repr(dict(response.headers)))

    send("PUT", "/api/v1/settings/nhentai-api-key", {"key": SENTINEL})
    send("PUT", "/api/v1/settings/nhentai-api-key", {"key": f"{SENTINEL} x"})
    send("PUT", "/api/v1/settings/nhentai-api-key", {"key": [SENTINEL]})
    send("PATCH", "/api/v1/settings", {"NHENTAI_API_KEY": SENTINEL})
    send("PATCH", "/api/v1/settings", {"DOWNLOAD_WORKERS": SENTINEL})
    send("PATCH", "/api/v1/settings", {"FILENAME_TITLE_TYPE": SENTINEL})
    send("POST", "/api/v1/runs", {"kind": "download", "ids": [SENTINEL]})
    send(
        "POST",
        "/api/v1/runs",
        {"kind": "download", "ids": [1], "overrides": {"download_workers": SENTINEL}},
    )
    send(
        "POST",
        "/api/v1/runs",
        {"kind": "download", "ids": [1], "overrides": {"nhentai_api_key": SENTINEL}},
    )
    send("POST", "/api/v1/runs", {"kind": "download", "ids": [999999]})
    assert server.runtime.worker.run_next() is True
    for path in (
        "/api/v1/settings",
        "/api/v1/settings/nhentai-api-key",
        "/api/v1/system",
        "/api/v1/runs",
        "/api/v1/runs/1",
        "/api/v1/runs/1/log",
        "/api/v1/health",
        "/api/v1/openapi.json",
    ):
        send("GET", path)
    assert server.http.get("/api/v1/runs/1").json()["status"] == "succeeded"
    assert all(SENTINEL not in text for text in answers)
    assert SENTINEL not in caplog.text
    logs = sorted((server.root / "log").rglob("*.log"))
    assert [p.name for p in logs] == ["1.log", "server.log"]
    assert all(SENTINEL not in p.read_text(encoding="utf-8") for p in logs)
    assert "settings changed keys=NHENTAI_API_KEY" in logs[1].read_text(encoding="utf-8")
    assert all(SENTINEL not in text for text in every_column_text(server.settings.database_path))
    key_row = server.sql("SELECT value FROM app_setting WHERE key = 'NHENTAI_API_KEY'")
    assert key_row == [(f'"{SENTINEL}"',)]


REFUSE_WRITES = (
    "CREATE TRIGGER refuse_insert BEFORE INSERT ON app_setting "
    "BEGIN SELECT RAISE(ABORT, 'settings are read-only'); END",
    "CREATE TRIGGER refuse_update BEFORE UPDATE ON app_setting "
    "BEGIN SELECT RAISE(ABORT, 'settings are read-only'); END",
)


def test_a_failed_key_write_is_a_503_and_the_key_reaches_no_log_or_answer(
    logged_server: Server, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    for statement in REFUSE_WRITES:
        logged_server.sql(statement)
    response = logged_server.http.put("/api/v1/settings/nhentai-api-key", json={"key": SENTINEL})
    assert response.status_code == 503
    assert response.json() == {"detail": "the database is busy or unavailable; try again"}
    assert SENTINEL not in response.text
    messages = [r.getMessage() for r in caplog.records]
    assert any(m.startswith("settings update failed keys=NHENTAI_API_KEY") for m in messages)
    assert any(m.startswith("request failed on the database") for m in messages)
    assert all(SENTINEL not in m for m in messages)
    assert SENTINEL not in caplog.text
    server_log = (logged_server.root / "log" / "server.log").read_text(encoding="utf-8")
    assert "settings update failed" in server_log and SENTINEL not in server_log
    assert (
        logged_server.http.get("/api/v1/settings/nhentai-api-key").json()["nhentai_api_key_set"]
        is False
    )


def test_a_database_error_on_any_route_is_a_503_with_one_log_line(
    server: Server, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def locked(*_args: object) -> None:
        raise OperationalError("SELECT app_run", {}, Exception("database is locked"))

    monkeypatch.setattr(store, "list_runs", locked)
    response = server.http.get("/api/v1/runs")
    assert response.status_code == 503
    assert response.json() == {"detail": "the database is busy or unavailable; try again"}
    lines = [
        r.getMessage() for r in caplog.records if "request failed on the database" in r.getMessage()
    ]
    assert len(lines) == 1
    assert lines[0].startswith(
        "request failed on the database path=/api/v1/runs error_type=OperationalError"
    )
    assert server.http.get("/api/v1/system").status_code == 200
