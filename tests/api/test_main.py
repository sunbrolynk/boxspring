# Standard library
import asyncio
import logging
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

# Third party
import httpx
import pytest
from sqlalchemy.exc import OperationalError
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

# Internal
from app import __version__
from app.api.middleware import CROSS_SITE, MAX_BODY_BYTES
from app.db.adopt import prepare_database
from app.services.auth.credentials import SESSION_COOKIE
from tests.conftest import FakeClock, rows
from tests.support import (
    OWNER,
    OWNER_PASSWORD,
    RUN_ROW,
    Server,
    cheap_owner_hash,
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
    schema = server.http.get("/api/openapi.json")
    assert schema.status_code == 200
    assert "/api/runs" in schema.json()["paths"]


@pytest.mark.parametrize(
    ("method", "path", "body", "status"),
    [
        ("GET", "/api/health", None, 200),
        ("GET", "/api/runs/999", None, 404),
        ("GET", "/nowhere", None, 404),
        ("POST", "/api/runs", {"kind": "nope"}, 422),
        ("PATCH", "/api/settings", {"DOWNLOAD_WORKERS": 0}, 422),
        ("POST", "/api/runs/999/cancel", None, 404),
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
        "/api/settings", content=oversize, headers={"content-type": "application/json"}
    )
    assert response.status_code == 413
    assert response.json() == {
        "detail": f"request body larger than {MAX_BODY_BYTES} bytes",
        "code": "TOO_LARGE",
    }
    assert {k: response.headers.get(k) for k in SECURITY} == SECURITY
    unreadable = server.http.patch(
        "/api/settings", content=b"{}", headers={"content-length": "abc"}
    )
    assert unreadable.status_code == 413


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
        "/api/settings",
        content=chunks(MAX_BODY_BYTES + 10),
        headers={"content-type": "application/json"},
    )
    assert over.status_code == 413
    assert server.runtime.settings.current.download_workers == 5
    under = server.http.patch(
        "/api/settings",
        content=chunks(MAX_BODY_BYTES - 100),
        headers={"content-type": "application/json"},
    )
    assert under.status_code == 422  # read in full, then refused for the unknown key only
    assert "pad cannot be changed here" in under.json()["detail"]


def test_health_answers_ok_with_the_version_and_nothing_else(server: Server) -> None:
    response = server.http.get("/api/health")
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
        response = server.http.get("/api/health")
        assert response.status_code == 503
        assert response.json() == {"status": "unavailable"}
    monkeypatch.setattr(server.runtime, "engine", real)
    for _ in range(3):
        assert server.http.get("/api/health").status_code == 200
    messages = [r.getMessage() for r in caplog.records if r.name == "app.services.runtime"]
    assert [m.split(" error_type")[0] for m in messages if "health" in m] == [
        "health check failed",
        "health check recovered",
    ]


def access_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "app.access"]


def test_the_access_log_is_on_by_default(tmp_path: Path) -> None:
    assert settings_for(tmp_path).access_log is True


def test_access_log_false_turns_it_off(server: Server, caplog: pytest.LogCaptureFixture) -> None:
    assert server.settings.access_log is False
    server.http.get("/api/system")
    assert access_lines(caplog) == []


def test_the_access_log_when_on_has_no_query_string_and_logs_health_probes(
    tmp_path: Path, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    with restored_logging(), serve(tmp_path, clock, access_log=True) as running:
        running.http.get("/api/health?probe=1")
        running.http.get("/api/runs?limit=5&token=secret-in-query")
    health, line = access_lines(caplog)
    assert health.startswith("request method=GET path=/api/health status=200 ms=")
    assert line.startswith("request method=GET path=/api/runs status=200 ms=")
    app_text = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("app"))
    assert "secret-in-query" not in app_text and "token" not in line


def test_system_shows_version_log_folder_uptime_and_key_state_only(server: Server) -> None:
    server.clock.now += 42
    body = server.http.get("/api/system").json()
    assert set(body.pop("timezone")) == {"name", "source", "utc_offset"}
    assert body == {
        "version": __version__,
        "log_dir": str(server.settings.log_path),
        "uptime_seconds": 42,
        "nhentai_key_state": "none",
    }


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


@pytest.mark.parametrize(
    ("host", "status"),
    [
        ("archive.example", 200),
        ("ARCHIVE.example:8443", 200),
        ("evil.example", 400),
        ("www.archive.example", 400),
        ("archive.example.evil.example", 400),
        ("127.0.0.1:8123", 200),
        ("[::1]", 200),
        ("[::1]:9000", 200),
        ("localhost", 200),
    ],
)
def test_allowed_hosts_add_names_beside_the_loopback_ones_and_refuse_the_rest(
    tmp_path: Path, clock: FakeClock, host: str, status: int
) -> None:
    with restored_logging(), serve(tmp_path, clock, ALLOWED_HOSTS="archive.example") as running:
        response = running.http.get("/api/system", headers={"host": host}, follow_redirects=False)
    assert response.status_code == status
    assert "location" not in response.headers


def test_a_name_allowed_only_with_www_is_refused_without_a_redirect(
    tmp_path: Path, clock: FakeClock
) -> None:
    with restored_logging(), serve(tmp_path, clock, ALLOWED_HOSTS="www.archive.example") as running:
        bare = running.http.get(
            "/api/system", headers={"host": "archive.example"}, follow_redirects=False
        )
        www = running.http.get("/api/system", headers={"host": "www.archive.example"})
    assert (bare.status_code, bare.headers.get("location")) == (400, None)
    assert www.status_code == 200


def test_a_wildcard_entry_allows_subdomains_but_not_the_domain_itself(
    tmp_path: Path, clock: FakeClock
) -> None:
    with restored_logging(), serve(tmp_path, clock, ALLOWED_HOSTS="*.example.com") as running:
        statuses = [
            running.http.get("/api/system", headers={"host": host}).status_code
            for host in ("archive.example.com", "a.b.example.com", "example.com", "badexample.com")
        ]
    assert statuses == [200, 200, 400, 400]


def test_an_underscore_name_matches_the_host_a_proxy_forwards_for_a_docker_service(
    tmp_path: Path, clock: FakeClock
) -> None:
    with restored_logging(), serve(tmp_path, clock, ALLOWED_HOSTS="boxspring_app") as running:
        statuses = [
            running.http.get("/api/system", headers={"host": host}).status_code
            for host in ("boxspring_app:8000", "boxspring-app", "boxspring_app.example")
        ]
    assert statuses == [200, 400, 400]


def test_an_ipv6_entry_matches_the_bracketed_host_a_browser_sends(
    tmp_path: Path, clock: FakeClock
) -> None:
    with restored_logging(), serve(tmp_path, clock, ALLOWED_HOSTS="FD00:0::5") as running:
        assert (
            running.http.get("/api/system", headers={"host": "[fd00::5]:8000"}).status_code == 200
        )
        assert running.http.get("/api/system", headers={"host": "[fd00::6]"}).status_code == 400


@pytest.mark.parametrize(
    ("values", "status"),
    [
        ({"HOST": "0.0.0.0"}, 200),
        ({"TRUSTED_PROXIES": "127.0.0.1"}, 400),
        ({"HOST": "0.0.0.0", "TRUSTED_PROXIES": "10.0.0.2"}, 400),
        ({}, 400),
    ],
)
def test_with_no_allowed_hosts_any_name_passes_only_beyond_loopback_without_a_proxy(
    tmp_path: Path, clock: FakeClock, values: dict[str, str], status: int
) -> None:
    with restored_logging(), serve(tmp_path, clock, env=values) as running:
        assert (
            running.http.get("/api/system", headers={"host": "evil.example"}).status_code == status
        )


PROXY, STRANGER = ("10.0.0.2", 41000), ("192.168.1.50", 41000)
PUBLIC_HOST = "archive.example"
LAN = {"HOST": "0.0.0.0", "ALLOWED_HOSTS": PUBLIC_HOST, "TRUSTED_PROXIES": PROXY[0]}


@pytest.fixture
def lan(tmp_path: Path, clock: FakeClock, cheap_scrypt: None) -> Iterator[Server]:
    """A server beyond loopback behind the reverse proxy at PROXY, with the owner's password."""
    with restored_logging(), serve(tmp_path, clock, env=LAN) as running:
        running.sql("UPDATE app_user SET password_hash = ?", cheap_owner_hash())
        yield running


def from_peer(
    server: Server,
    peer: tuple[str, int],
    method: str,
    path: str,
    headers: dict[str, str],
    body: object = None,
) -> httpx.Response:
    """One request from peer, through the proxy-header handling uvicorn puts in front."""
    trusted = list(server.settings.trusted_proxies)
    app = ProxyHeadersMiddleware(server.app, trusted_hosts=trusted)  # type: ignore[arg-type]

    async def send() -> httpx.Response:
        transport = httpx.ASGITransport(app=app, client=peer)  # type: ignore[arg-type]
        async with httpx.AsyncClient(transport=transport, base_url=f"http://{PUBLIC_HOST}") as http:
            return await http.request(method, path, headers=headers, json=body)

    return asyncio.run(send())


def log_in_from(
    server: Server,
    peer: tuple[str, int],
    client: str,
    password: str = OWNER_PASSWORD,
    username: str = OWNER,
    proto: str = "https",
) -> httpx.Response:
    headers = {"x-forwarded-for": client, "x-forwarded-proto": proto}
    body = {"username": username, "password": password, "remember": False}
    return from_peer(server, peer, "POST", "/api/session", headers, body)


def secure_cookie(response: httpx.Response) -> bool:
    [header] = [h for h in response.headers.get_list("set-cookie") if SESSION_COOKIE in h]
    return "secure" in [part.strip().lower() for part in header.split(";")]


def test_https_at_a_trusted_proxy_marks_the_session_cookie_secure(lan: Server) -> None:
    trusted = log_in_from(lan, PROXY, "203.0.113.7")
    assert trusted.status_code == 204 and secure_cookie(trusted)
    plain = log_in_from(lan, PROXY, "203.0.113.7", proto="http")
    assert plain.status_code == 204 and not secure_cookie(plain)
    stranger = log_in_from(lan, STRANGER, "203.0.113.7")
    assert stranger.status_code == 204 and not secure_cookie(stranger)


def test_the_public_https_origin_passes_the_cross_site_check_only_from_the_proxy(
    lan: Server,
) -> None:
    headers = {
        "authorization": f"Bearer {lan.token}",
        "origin": f"https://{PUBLIC_HOST}",
        "x-forwarded-proto": "https",
        "x-forwarded-for": "203.0.113.7",
    }
    body = {"LIBRARY_SPLIT": 7}
    refused = from_peer(lan, STRANGER, "PATCH", "/api/settings", headers, body)
    assert (refused.status_code, refused.content) == (403, CROSS_SITE)
    assert lan.runtime.settings.current.library_split == 0
    passed = from_peer(lan, PROXY, "PATCH", "/api/settings", headers, body)
    assert passed.status_code == 200
    assert lan.runtime.settings.current.library_split == 7


def test_two_clients_behind_the_trusted_proxy_are_throttled_separately(lan: Server) -> None:
    for number in range(10):
        assert log_in_from(lan, PROXY, "203.0.113.1", username=f"guess-{number}").status_code == 401
    assert log_in_from(lan, PROXY, "203.0.113.1").status_code == 429
    assert log_in_from(lan, PROXY, "203.0.113.2").status_code == 204


def test_clients_forwarded_by_an_untrusted_peer_share_its_throttle(lan: Server) -> None:
    for number in range(10):
        failed = log_in_from(lan, STRANGER, "203.0.113.1", username=f"guess-{number}")
        assert failed.status_code == 401
    assert log_in_from(lan, STRANGER, "203.0.113.2").status_code == 429
