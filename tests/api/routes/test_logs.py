# Standard library
import logging
from pathlib import Path

# Third party
import pytest

# Internal
from app.core.logging import local_time
from app.services.auth.scopes import Scope
from tests.api.routes.test_tokens import bearer
from tests.conftest import FakeClock
from tests.support import (
    Server,
    cheap_owner_hash,
    cookie,
    log_in,
    restored_logging,
    serve,
    session_of,
)

SERVER_LINES = b"[2026-12-29T10:00:00+00:00] INFO    app.x: one\n" + (
    b"[2026-12-29T10:00:01+00:00] WARNING app.x: two\n"
)


def make(server: Server, relpath: str, body: bytes = b"line\n") -> Path:
    path = server.settings.log_path / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    return path


def test_the_list_shows_each_log_with_its_state(server: Server) -> None:
    running = server.add_run("running")
    ended = server.add_run("failed", finished_at="2026-12-27T00:00:00+00:00")
    make(server, "server.log", SERVER_LINES)
    make(server, f"runs/{running}.log")
    make(server, f"runs/{ended}.log", b"ab\n")
    make(server, "2025-01-01.log", b"rust\n")
    body = server.http.get("/api/logs").json()
    assert body["folder"] == str(server.settings.log_path)
    assert body["total_bytes"] == len(SERVER_LINES) + 5 + 3
    files = {entry["path"]: entry for entry in body["files"]}
    assert set(files) == {"server.log", f"runs/{running}.log", f"runs/{ended}.log"}
    mtime = (server.settings.log_path / "server.log").stat().st_mtime
    assert files["server.log"] == {
        "path": "server.log",
        "kind": "server",
        "run_id": None,
        "bytes": len(SERVER_LINES),
        "modified": local_time(mtime).isoformat(timespec="seconds"),
        "active": True,
        "deletable": False,
    }
    assert (files[f"runs/{running}.log"]["active"], files[f"runs/{running}.log"]["deletable"]) == (
        True,
        False,
    )
    assert files[f"runs/{ended}.log"] | {"modified": None} == {
        "path": f"runs/{ended}.log",
        "kind": "run",
        "run_id": ended,
        "bytes": 3,
        "modified": None,
        "active": False,
        "deletable": True,
    }


def test_a_file_reads_as_numbered_lines_and_polls_from_its_cursor(server: Server) -> None:
    path = make(server, "server.log", SERVER_LINES)
    first = server.http.get("/api/logs/file", params={"path": "server.log"}).json()
    assert [(line["n"], line["level"], line["text"]) for line in first["lines"]] == [
        (1, "INFO", "one"),
        (2, "WARNING", "two"),
    ]
    with path.open("ab") as handle:
        handle.write(b"[2026-12-29T10:00:02+00:00] ERROR   app.x: three\n")
    polled = server.http.get(
        "/api/logs/file", params={"path": "server.log", "after": first["cursor"]}
    ).json()
    assert [(line["n"], line["text"]) for line in polled["lines"]] == [(3, "three")]
    warned = server.http.get("/api/logs/file", params={"path": "server.log", "level": "WARNING"})
    assert [line["n"] for line in warned.json()["lines"]] == [2, 3]


@pytest.mark.parametrize(
    "params",
    [
        {"path": "server.log", "q": "x" * 201},
        {"path": "server.log", "q": ""},
        {"path": "server.log", "tail_bytes": 0},
        {"path": "server.log", "tail_bytes": 1024 * 1024 + 1},
        {"path": "server.log", "level": "TRACE"},
        {"path": "server.log", "level": "warning"},
        {"path": "server.log", "after": "abc"},
        {"path": "server.log", "after": "1:2:3"},
        {"path": "server.log", "after": "-1:2"},
        {"path": "server.log", "after": "1" * 21 + ":2"},
        {"path": "runs/" + "1" * 32 + ".log"},
        {"path": ""},
        {},
    ],
)
def test_a_bad_query_is_a_422(server: Server, params: dict[str, object]) -> None:
    make(server, "server.log", SERVER_LINES)
    assert server.http.get("/api/logs/file", params=params).status_code == 422


@pytest.mark.parametrize(
    "params",
    [
        {"q": "x" * 200},
        {"q": "x"},
        {"tail_bytes": 1},
        {"tail_bytes": 1024 * 1024},
        {"level": "CRITICAL"},
        {"after": "1" * 20 + ":" + "2" * 20},
    ],
)
def test_the_edges_of_each_query_are_accepted(server: Server, params: dict[str, object]) -> None:
    make(server, "server.log", SERVER_LINES)
    response = server.http.get("/api/logs/file", params={"path": "server.log", **params})
    assert response.status_code == 200


@pytest.mark.parametrize(
    "path", ["../db/db.sqlite", "2025-01-01.log", "runs/1.log", "server.log.1", "/etc/passwd"]
)
def test_a_name_off_the_allowlist_or_missing_is_a_bare_404(server: Server, path: str) -> None:
    make(server, "2025-01-01.log", b"rust\n")
    for route in ("/api/logs/file", "/api/logs/download"):
        response = server.http.get(route, params={"path": path})
        assert response.status_code == 404
        assert response.json() == {"detail": "no such log file"}


def test_a_download_is_the_raw_file_as_an_attachment(server: Server) -> None:
    body = SERVER_LINES + b"\tcontinued \xff\n"
    make(server, "runs/12.log.1", body)
    response = server.http.get("/api/logs/download", params={"path": "runs/12.log.1"})
    assert response.status_code == 200
    assert response.content == body
    assert response.headers["content-type"] == "text/plain; charset=utf-8"
    assert response.headers["content-disposition"] == 'attachment; filename="runs-12.log.1"'


def test_the_old_run_log_route_gives_the_same_bytes(server: Server) -> None:
    run_id = server.add_run("succeeded", finished_at="2026-12-27T00:00:00+00:00")
    make(server, f"runs/{run_id}.log", SERVER_LINES)
    old = server.http.get(f"/api/runs/{run_id}/log")
    new = server.http.get("/api/logs/download", params={"path": f"runs/{run_id}.log"})
    assert old.content == new.content == SERVER_LINES
    assert old.headers["x-log-offset"] == str(len(SERVER_LINES))


def test_a_read_token_reads_every_log_but_cannot_delete(browser: Server) -> None:
    make(browser, "server.log", SERVER_LINES)
    make(browser, "security.log", b"sign-in\n")
    make(browser, "server.log.1")
    for scope in (Scope.READ, Scope.ADMIN):
        headers = bearer(browser.engine, scope)
        for path in ("server.log", "security.log"):
            read = browser.http.get("/api/logs/file", params={"path": path}, headers=headers)
            assert read.status_code == 200
            got = browser.http.get("/api/logs/download", params={"path": path}, headers=headers)
            assert got.status_code == 200
        assert browser.http.get("/api/logs", headers=headers).status_code == 200
        refused = browser.http.delete(
            "/api/logs/file", params={"path": "server.log.1"}, headers=headers
        )
        assert refused.status_code == 403
    assert (browser.settings.log_path / "server.log.1").exists()


def test_an_admin_session_deletes_and_is_refused_on_a_kept_file(
    browser: Server, caplog: pytest.LogCaptureFixture
) -> None:
    make(browser, "server.log.1")
    make(browser, "security.log")
    session = cookie(session_of(log_in(browser.http)))
    caplog.clear()
    deleted = browser.http.delete(
        "/api/logs/file", params={"path": "server.log.1"}, headers=session
    )
    assert deleted.status_code == 204
    assert not (browser.settings.log_path / "server.log.1").exists()
    refused = browser.http.delete(
        "/api/logs/file", params={"path": "security.log"}, headers=session
    )
    assert refused.status_code == 409
    assert "SECURITY_LOG_DAYS" in refused.json()["detail"]
    assert (browser.settings.log_path / "security.log").exists()
    lines = [r.getMessage() for r in caplog.records if r.name.startswith("app.auth")]
    assert lines[0] == "log file deleted path=server.log.1 bytes=5"
    assert lines[1].startswith("log file delete refused path=security.log reason=")
    ends = [r.getMessage() for r in caplog.records if " end outcome=" in r.getMessage()]
    assert any(m.startswith("delete_log end outcome=refused") for m in ends)


def test_a_running_runs_log_cannot_be_deleted(browser: Server) -> None:
    run_id = browser.add_run("running")
    make(browser, f"runs/{run_id}.log")
    session = cookie(session_of(log_in(browser.http)))
    response = browser.http.delete(
        "/api/logs/file", params={"path": f"runs/{run_id}.log"}, headers=session
    )
    assert response.status_code == 409
    assert response.json() == {
        "detail": f"run {run_id} has not ended; its log can be deleted once it has"
    }


def access_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "app.access"]


def test_every_log_read_is_an_access_line_but_a_live_poll_is_not(
    tmp_path: Path, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    with restored_logging(), serve(tmp_path, clock, access_log=True) as running:
        make(running, "server.log", SERVER_LINES)
        first = running.http.get("/api/logs/file", params={"path": "server.log"}).json()
        running.http.get("/api/logs/file", params={"path": "server.log", "after": first["cursor"]})
        running.http.get("/api/logs/download", params={"path": "server.log", "after": "1:1"})
        running.http.get("/api/logs")
    assert [line.split(" status=")[0] for line in access_lines(caplog)] == [
        "request method=GET path=/api/logs/file",
        "request method=GET path=/api/logs/download",
        "request method=GET path=/api/logs",
    ]


def test_a_poll_that_is_refused_or_not_a_get_is_still_an_access_line(
    tmp_path: Path, clock: FakeClock, caplog: pytest.LogCaptureFixture, cheap_scrypt: None
) -> None:
    caplog.set_level(logging.INFO)
    with restored_logging(), serve(tmp_path, clock, access_log=True) as running:
        make(running, "server.log", SERVER_LINES)
        make(running, "server.log.1")
        poll = {"path": "server.log", "after": "1:1"}
        running.http.get("/api/logs/file", params=poll, headers={"Authorization": "Bearer x"})
        running.http.get("/api/logs/file", params={**poll, "path": "../../etc/passwd"})
        running.http.get("/api/logs/file", params={**poll, "after": "x"})
        running.http.delete("/api/logs/file", params={"path": "server.log.1", "after": "1:1"})
        running.sql("UPDATE app_user SET password_hash = ?", cheap_owner_hash())
        del running.http.headers["Authorization"]
        session = cookie(session_of(log_in(running.http)))
        running.http.delete(
            "/api/logs/file", params={"path": "server.log.1", "after": "1:1"}, headers=session
        )
    lines = [line.split(" ms=")[0] for line in access_lines(caplog)]
    assert lines[:4] == [
        "request method=GET path=/api/logs/file status=401",
        "request method=GET path=/api/logs/file status=404",
        "request method=GET path=/api/logs/file status=422",
        "request method=DELETE path=/api/logs/file status=403",
    ]
    assert lines[-1] == "request method=DELETE path=/api/logs/file status=204"


def test_a_delete_the_system_refuses_is_a_500_that_ends_failed(
    browser: Server, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    make(browser, "server.log.1")
    session = cookie(session_of(log_in(browser.http)))

    def denied(self: Path, missing_ok: bool = False) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "unlink", denied)
    caplog.clear()
    response = browser.http.delete(
        "/api/logs/file", params={"path": "server.log.1"}, headers=session
    )
    assert response.status_code == 500
    assert "permission to delete the file was refused" in response.json()["detail"]
    [end] = [r.getMessage() for r in caplog.records if r.getMessage().startswith("delete_log end")]
    assert "outcome=failed" in end
