# Standard library
import logging
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

# Third party
import pytest
from sqlalchemy.exc import OperationalError, SQLAlchemyError

# Internal
from app.core.logging import configure_logging
from app.services.auth import credentials
from app.services.auth.credentials import TokenRequest
from app.services.auth.scopes import Scope
from app.services.auth.setup import setup_path
from app.services.runs import store
from tests.conftest import FakeClock
from tests.support import (
    OWNER_PASSWORD,
    Server,
    cookie,
    log_in,
    restored_logging,
    serve,
    session_of,
)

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
        ("POST", "/api/runs", {"kind": "download", "ids": [SENTINEL]}),
        ("POST", "/api/runs", {"kind": SENTINEL, "ids": [1]}),
        ("POST", "/api/runs", {"kind": "download", "tags": [{"x": SENTINEL}]}),
        ("PUT", "/api/settings/nhentai-api-key", {"key": [SENTINEL]}),
        ("PUT", "/api/settings/nhentai-api-key", {"key": {"k": SENTINEL}}),
        ("PATCH", "/api/settings", [SENTINEL]),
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
        "/api/runs",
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

    send("PUT", "/api/settings/nhentai-api-key", {"key": SENTINEL})
    send("PUT", "/api/settings/nhentai-api-key", {"key": f"{SENTINEL} x"})
    send("PUT", "/api/settings/nhentai-api-key", {"key": [SENTINEL]})
    send("PATCH", "/api/settings", {"NHENTAI_API_KEY": SENTINEL})
    send("PATCH", "/api/settings", {"DOWNLOAD_WORKERS": SENTINEL})
    send("PATCH", "/api/settings", {"FILENAME_TITLE_TYPE": SENTINEL})
    send("POST", "/api/runs", {"kind": "download", "ids": [SENTINEL]})
    send(
        "POST",
        "/api/runs",
        {"kind": "download", "ids": [1], "overrides": {"download_workers": SENTINEL}},
    )
    send(
        "POST",
        "/api/runs",
        {"kind": "download", "ids": [1], "overrides": {"nhentai_api_key": SENTINEL}},
    )
    send("POST", "/api/runs", {"kind": "download", "ids": [999999]})
    assert server.runtime.worker.run_next() is True
    for path in (
        "/api/settings",
        "/api/settings/nhentai-api-key",
        "/api/system",
        "/api/runs",
        "/api/runs/1",
        "/api/runs/1/log",
        "/api/health",
        "/api/openapi.json",
    ):
        send("GET", path)
    assert server.http.get("/api/runs/1").json()["status"] == "succeeded"
    assert all(SENTINEL not in text for text in answers)
    assert SENTINEL not in caplog.text
    logs = sorted((server.root / "log").rglob("*.log"))
    assert [p.name for p in logs] == ["1.log", "security.log", "server.log"]
    assert all(SENTINEL not in p.read_text(encoding="utf-8") for p in logs)
    assert "settings changed keys=NHENTAI_API_KEY" in logs[2].read_text(encoding="utf-8")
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
    response = logged_server.http.put("/api/settings/nhentai-api-key", json={"key": SENTINEL})
    assert response.status_code == 503
    assert response.json() == {
        "detail": "the database is busy or unavailable; try again",
        "code": "DATABASE_BUSY",
    }
    assert SENTINEL not in response.text
    messages = [r.getMessage() for r in caplog.records]
    assert any(m.startswith("settings update failed keys=NHENTAI_API_KEY") for m in messages)
    assert any(m.startswith("request failed on the database") for m in messages)
    assert all(SENTINEL not in m for m in messages)
    assert SENTINEL not in caplog.text
    server_log = (logged_server.root / "log" / "server.log").read_text(encoding="utf-8")
    assert "settings update failed" in server_log and SENTINEL not in server_log
    assert (
        logged_server.http.get("/api/settings/nhentai-api-key").json()["nhentai_api_key_set"]
        is False
    )


def test_a_database_error_on_any_route_is_a_503_with_one_log_line(
    server: Server, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def locked(*_args: object) -> None:
        raise OperationalError("SELECT app_run", {}, Exception("database is locked"))

    monkeypatch.setattr(store, "list_runs", locked)
    response = server.http.get("/api/runs")
    assert response.status_code == 503
    assert response.json() == {
        "detail": "the database is busy or unavailable; try again",
        "code": "DATABASE_BUSY",
    }
    lines = [
        r.getMessage() for r in caplog.records if "request failed on the database" in r.getMessage()
    ]
    assert len(lines) == 1
    assert lines[0].startswith(
        "request failed on the database path=/api/runs error_type=OperationalError"
    )
    assert server.http.get("/api/system").status_code == 200


WRONG_PASSWORD = "sentinel-wrong-password-a81f"
FIRST_PASSWORD = "sentinel-first-password-73c2"
SECOND_PASSWORD = "sentinel-second-password-0d5e"


@pytest.fixture
def first_start(tmp_path: Path, clock: FakeClock, cheap_scrypt: None) -> Iterator[Server]:
    """No account yet, the access log on and every line also in log/server.log."""
    with restored_logging():
        configure_logging(True, tmp_path / "log")
        with serve(tmp_path, clock, auth=False, access_log=True) as running:
            yield running


def test_no_password_code_token_or_cookie_reaches_a_log_an_answer_or_the_database(
    first_start: Server, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    server, http = first_start, first_start.http
    code = setup_path(server.settings.database_path).read_text(encoding="ascii").strip()
    answers: list[str] = []
    secrets: list[str] = [code, WRONG_PASSWORD, FIRST_PASSWORD, SECOND_PASSWORD]

    def send(
        method: str, path: str, body: object = None, once: bool = False, **options: Any
    ) -> Any:
        response = http.request(method, path, json=body, **options)
        http.cookies.clear()
        if once:
            # Set-Cookie and a new token's body are the one place each secret is handed over.
            answers.append(repr([(k, v) for k, v in response.headers.items() if k != "set-cookie"]))
            if "set-cookie" in response.headers:
                secrets.append(session_of(response))
        else:
            answers.append(response.text + repr(dict(response.headers)))
        return response

    def claim(setup_code: str, once: bool = False) -> Any:
        body = {"code": setup_code, "username": "sweeper", "password": FIRST_PASSWORD}
        return send("POST", "/api/setup", body, once=once)

    claim(code[::-1])
    claim(code, once=True)
    send("POST", "/api/session", {"username": "sweeper", "password": WRONG_PASSWORD})
    send("POST", "/api/session", {"username": "nobody", "password": FIRST_PASSWORD})
    login = {"username": "sweeper", "password": FIRST_PASSWORD, "remember": True}
    session = cookie(session_of(send("POST", "/api/session", login, once=True)))
    for scope, extra in (("read", {}), ("admin", {"current_password": FIRST_PASSWORD})):
        made = send(
            "POST",
            "/api/tokens",
            {"name": scope, "scope": scope, **extra},
            once=True,
            headers=session,
        )
        secrets.append(made.json()["token"])
    send(
        "POST",
        "/api/tokens",
        {"name": "x", "scope": "admin", "current_password": WRONG_PASSWORD},
        headers=session,
    )
    send("GET", "/api/system", headers={"Authorization": f"Bearer {secrets[-2]}"})
    send("GET", "/api/tokens", headers=session)
    send("GET", "/api/sessions", headers=session)
    send("GET", "/api/session", headers=session)
    send(
        "PUT",
        "/api/account/password",
        {"current_password": WRONG_PASSWORD, "new_password": SECOND_PASSWORD},
        headers=session,
    )
    changed = send(
        "PUT",
        "/api/account/password",
        {"current_password": FIRST_PASSWORD, "new_password": SECOND_PASSWORD},
        once=True,
        headers=session,
    )
    send("GET", "/api/session", headers=session)
    send("DELETE", "/api/session", headers=cookie(session_of(changed)))
    # The code, three passwords, three cookies (setup, login, change) and two tokens.
    assert len(secrets) == 4 + 3 + 2
    assert all(secret not in text for secret in secrets for text in answers)
    assert all(secret not in caplog.text for secret in secrets)
    logs = sorted((server.root / "log").rglob("*.log"))
    assert [p.name for p in logs] == ["security.log", "server.log"]
    security_text, log_text = (p.read_text(encoding="utf-8") for p in logs)
    assert "setup code claimed user_id=1" in log_text and "password changed user_id=1" in log_text
    assert all(secret not in text for secret in secrets for text in (log_text, security_text))
    database = server.settings.database_path
    raw = b"".join(p.read_bytes() for p in database.parent.glob(database.name + "*"))
    assert all(secret.encode() not in raw for secret in secrets)


def test_a_failed_session_write_is_a_503_whose_error_text_holds_no_value(
    browser: Server, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    browser.sql(
        "CREATE TRIGGER refuse_token BEFORE INSERT ON app_token "
        "BEGIN SELECT RAISE(ABORT, 'credentials are read-only'); END"
    )
    response = log_in(browser.http, headers={"user-agent": SENTINEL})
    assert response.status_code == 503
    assert "set-cookie" not in response.headers
    assert "request failed on the database" in caplog.text
    assert "credentials are read-only" in caplog.text
    assert SENTINEL not in caplog.text and OWNER_PASSWORD not in caplog.text


def test_str_of_a_failed_token_write_hides_the_values_it_bound(browser: Server) -> None:
    browser.sql(
        "CREATE TRIGGER refuse_token BEFORE INSERT ON app_token "
        "BEGIN SELECT RAISE(ABORT, 'credentials are read-only'); END"
    )
    with pytest.raises(SQLAlchemyError) as caught:
        credentials.create_token(browser.engine, 1, TokenRequest(SENTINEL, Scope.READ), via="test")
    assert "credentials are read-only" in str(caught.value)
    assert SENTINEL not in str(caught.value) and "bxs_" not in str(caught.value)
