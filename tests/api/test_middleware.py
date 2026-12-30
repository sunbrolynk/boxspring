# Standard library
import asyncio
import logging
from pathlib import Path

# Third party
import pytest
from sqlalchemy.exc import OperationalError
from starlette.types import Message, Receive, Send
from starlette.types import Scope as ASGIScope
from starlette.websockets import WebSocketDisconnect

# Internal
from app.api import middleware
from app.services.auth import credentials
from app.services.auth.credentials import TokenRequest
from app.services.auth.scopes import Scope
from tests.api.test_main import LAN, PROXY, STRANGER, from_peer
from tests.api.test_scopes import EXPECTED
from tests.conftest import FakeClock
from tests.support import Server, cookie, log_in, restored_logging, serve, session_of

SECURITY = {
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
    "cache-control": "no-store",
    "x-frame-options": "DENY",
    "cross-origin-resource-policy": "same-origin",
}
# One request per write route; each is harmless when it gets through.
WRITES = [
    ("POST", "/api/runs/999/cancel", None),
    ("PUT", "/api/settings/nhentai-api-key", {"key": [1]}),
    ("PATCH", "/api/settings", {"LIBRARY_SPLIT": 7}),
    ("DELETE", "/api/settings/nhentai-api-key", None),
]
PASSED = {"POST": 404, "PUT": 422, "PATCH": 200, "DELETE": 200}


def security(response: object) -> dict[str, str | None]:
    headers = response.headers  # type: ignore[attr-defined]
    return {k: headers.get(k) for k in SECURITY}


@pytest.mark.parametrize(("method", "path", "body"), [("GET", "/api/system", None), *WRITES])
def test_a_host_that_is_not_this_computer_is_refused_with_400(
    server: Server, method: str, path: str, body: object
) -> None:
    response = server.http.request(method, path, json=body, headers={"host": "evil.example"})
    assert response.status_code == 400
    assert security(response) == SECURITY
    # The PATCH sends 7, not the default 0: still 0 means it never took effect.
    assert server.runtime.settings.current.library_split == 0


@pytest.mark.parametrize(
    "host", ["127.0.0.1", "127.0.0.1:8000", "localhost", "localhost:51234", "[::1]", "[::1]:9000"]
)
def test_this_computers_names_pass_on_any_port(server: Server, host: str) -> None:
    assert server.http.get("/api/system", headers={"host": host}).status_code == 200
    patched = server.http.patch("/api/settings", json={"LIBRARY_SPLIT": 0}, headers={"host": host})
    assert patched.status_code == 200


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
@pytest.mark.parametrize(
    ("headers", "allowed"),
    [
        ({"sec-fetch-site": "cross-site"}, False),
        ({"sec-fetch-site": "same-site"}, False),
        ({"sec-fetch-site": "same-origin"}, True),
        ({"sec-fetch-site": "none"}, True),
        # Sec-Fetch-Site decides when present, even over a matching Origin.
        ({"sec-fetch-site": "cross-site", "origin": "http://127.0.0.1"}, False),
        ({"origin": "http://evil.example"}, False),
        ({"origin": "null"}, False),
        ({"origin": "https://127.0.0.1"}, False),
        ({"origin": "http://127.0.0.1:8000"}, False),
        ({"origin": "http://127.0.0.1"}, True),
        ({}, True),
    ],
)
def test_a_write_from_another_site_is_refused_with_403(
    server: Server, method: str, headers: dict[str, str], allowed: bool
) -> None:
    [(_, path, body)] = [w for w in WRITES if w[0] == method]
    response = server.http.request(method, path, json=body, headers=headers)
    if allowed:
        assert response.status_code == PASSED[method]
    else:
        assert response.status_code == 403
        assert response.headers["content-type"] == "application/json"
        assert response.json() == {"detail": "cross-site request refused", "code": "CROSS_SITE"}
        assert security(response) == SECURITY


def test_a_write_is_refused_before_it_takes_effect(server: Server) -> None:
    response = server.http.patch(
        "/api/settings", json={"LIBRARY_SPLIT": 5}, headers={"origin": "http://evil.example"}
    )
    assert response.status_code == 403
    assert server.runtime.settings.current.library_split == 0


def test_a_read_from_another_site_passes(server: Server) -> None:
    for headers in ({"origin": "http://evil.example"}, {"sec-fetch-site": "cross-site"}):
        assert server.http.get("/api/system", headers=headers).status_code == 200


def test_the_origin_matches_the_host_with_its_port(server: Server) -> None:
    response = server.http.patch(
        "/api/settings",
        json={"LIBRARY_SPLIT": 0},
        headers={"host": "localhost:8123", "origin": "http://localhost:8123"},
    )
    assert response.status_code == 200
    other = server.http.patch(
        "/api/settings",
        json={"LIBRARY_SPLIT": 0},
        headers={"host": "localhost:8123", "origin": "http://localhost:8124"},
    )
    assert other.status_code == 403


UNAUTHENTICATED = {
    "detail": "sign in, or send a valid API token as a Bearer token",
    "code": "UNAUTHENTICATED",
}
PRIVATE_ROUTES = [
    key for key, rule in EXPECTED.items() if rule is not None and key[1].startswith("/api/")
]
UNKNOWN_API = ["/api/nope", "/api/runs/1/nope", "/api/v2/runs", "/api/", "/api/health/"]
PAGES = ["/", "/runs/5", "/index.html", "/api", "/login/", "/assets", "/favicon.ico/x"]
PUBLIC_PAGES = ["/login", "/setup", "/favicon.ico", "/assets/app.js"]
# Every page off the public list, by any method, and the public pages by any method but GET.
REDIRECTED = [(method, path) for method in ("GET", "POST", "HEAD") for path in PAGES] + [
    (method, path) for method in ("POST", "HEAD") for path in PUBLIC_PAGES
]


def assert_unauthenticated(response: object) -> None:
    assert response.status_code == 401  # type: ignore[attr-defined]
    assert response.json() == UNAUTHENTICATED  # type: ignore[attr-defined]
    assert response.headers["www-authenticate"] == "Bearer"  # type: ignore[attr-defined]
    assert security(response) == SECURITY


@pytest.mark.parametrize(
    ("method", "path"), PRIVATE_ROUTES, ids=[" ".join(k) for k in PRIVATE_ROUTES]
)
def test_every_private_route_without_a_credential_is_401(
    browser: Server, method: str, path: str
) -> None:
    response = browser.http.request(method, path.replace("{", "").replace("}", ""), json={})
    assert_unauthenticated(response)


@pytest.mark.parametrize("method", ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
@pytest.mark.parametrize("path", UNKNOWN_API)
def test_an_unknown_api_path_is_401_not_404_without_a_credential(
    browser: Server, method: str, path: str
) -> None:
    response = browser.http.request(method, path)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


def test_an_unknown_api_path_is_404_once_signed_in(browser: Server) -> None:
    secret = session_of(log_in(browser.http))
    assert browser.http.get("/api/nope", headers=cookie(secret)).status_code == 404


@pytest.mark.parametrize(("method", "path"), REDIRECTED)
def test_a_page_without_a_credential_goes_to_login_with_no_next(
    browser: Server, method: str, path: str
) -> None:
    response = browser.http.request(method, path, follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"] == "/login"
    assert response.content == b""


def test_a_page_before_any_account_exists_goes_to_setup(
    tmp_path: object, clock: FakeClock, cheap_scrypt: None
) -> None:
    with restored_logging(), serve(tmp_path, clock, auth=False) as server:  # type: ignore[arg-type]
        for path in ("/", "/runs/5", "/anything"):
            response = server.http.get(path, follow_redirects=False)
            assert (response.status_code, response.headers["location"]) == (302, "/setup")


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/health"),
        ("GET", "/api/setup"),
        ("POST", "/api/session"),
        ("POST", "/api/setup"),
    ],
)
def test_the_public_routes_answer_without_a_credential(
    browser: Server, method: str, path: str
) -> None:
    assert browser.http.request(method, path, json={}).status_code in (200, 404, 422)


def test_the_openapi_schema_needs_the_read_scope(browser: Server) -> None:
    assert_unauthenticated(browser.http.get("/api/openapi.json"))
    secret, _row = credentials.create_token(
        browser.engine, 1, TokenRequest("reader", Scope.READ), via="test"
    )
    response = browser.http.get("/api/openapi.json", headers={"Authorization": f"Bearer {secret}"})
    assert response.status_code == 200 and "/api/runs" in response.json()["paths"]


@pytest.mark.parametrize("failing", ["authenticate", "has_account"])
def test_a_database_failure_in_the_gate_is_503_with_one_log_line(
    browser: Server,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failing: str,
) -> None:
    def locked(*_args: object) -> None:
        raise OperationalError("SELECT app_token", {}, Exception("database is locked"))

    monkeypatch.setattr(middleware, failing, locked)
    for path in ("/api/system", "/"):
        if failing == "has_account" and path.startswith("/api/"):
            continue
        response = browser.http.get(path, follow_redirects=False)
        assert response.status_code == 503
        assert response.json() == {
            "detail": "the database is busy or unavailable; try again",
            "code": "DATABASE_BUSY",
        }
    lines = [
        r for r in caplog.records if "credential check failed on the database" in r.getMessage()
    ]
    assert len(lines) == (2 if failing == "authenticate" else 1)


def test_a_websocket_is_closed_with_policy_violation_before_it_opens(browser: Server) -> None:
    with pytest.raises(WebSocketDisconnect) as closed:
        with browser.http.websocket_connect("/api/ws", headers={"host": "127.0.0.1"}):
            pass
    assert closed.value.code == 1008


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (b"0" * 18 + b"7", 7),
        (b"1" * 20, middleware.MAX_BODY_BYTES + 1),
        (b"9" * 5000, middleware.MAX_BODY_BYTES + 1),
        (b"\xb2", middleware.MAX_BODY_BYTES + 1),
    ],
)
def test_a_declared_length_reads_at_most_19_digits_and_never_raises(
    value: bytes, expected: int
) -> None:
    scope = {"headers": [(b"content-length", value)]}
    assert middleware._declared_length(scope) == expected


PROXY_WARNING = "a request likely came through a proxy but TRUSTED_PROXIES is not set"
IGNORED_WARNING = "is not in TRUSTED_PROXIES"
SENTINEL_TOKEN = "sentinel-token-3c9e1a"


def proxy_warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if PROXY_WARNING in r.getMessage()]


@pytest.mark.parametrize(
    "forwarded",
    [
        {"x-forwarded-for": "203.0.113.7"},
        {"x-forwarded-proto": "https"},
        {"X-Forwarded-For": "203.0.113.7", "X-Forwarded-Proto": "https"},
    ],
)
def test_forwarded_requests_without_trusted_proxies_warn_once(
    server: Server, caplog: pytest.LogCaptureFixture, forwarded: dict[str, str]
) -> None:
    for _ in range(2):
        assert server.http.get("/api/system", headers=forwarded).status_code == 200
    [record] = proxy_warnings(caplog)
    assert record.levelno == logging.WARNING
    assert "may be refused as cross-site" in record.getMessage()
    assert "set TRUSTED_PROXIES to the proxy's address" in record.getMessage()


def test_requests_without_forwarding_headers_never_warn(
    server: Server, caplog: pytest.LogCaptureFixture
) -> None:
    for headers in ({}, {"x-forwarded-host": "archive.example"}, {"via": "1.1 proxy"}):
        assert server.http.get("/api/system", headers=headers).status_code == 200
    assert proxy_warnings(caplog) == []


def ignored_warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if IGNORED_WARNING in r.getMessage()]


@pytest.mark.parametrize(
    ("proxies", "peer", "headers"),
    [
        ("10.0.0.2", PROXY, {"x-forwarded-for": "203.0.113.7", "x-forwarded-proto": "https"}),
        ("10.0.0.2", PROXY, {"x-forwarded-proto": "https"}),
        ("10.0.0.0/24", ("10.0.0.9", 41000), {"x-forwarded-for": "203.0.113.7"}),
        ("10.0.0.2", PROXY, {"x-forwarded-for": "203.0.113.7:5000"}),
        ("10.0.0.2", PROXY, {"x-forwarded-for": "[2001:db8::7]:5000"}),
        ("10.0.0.2", PROXY, {"x-forwarded-for": "198.51.100.4, 203.0.113.7"}),
        ("10.0.0.2", STRANGER, {}),
    ],
    ids=["for-and-proto", "proto-only", "network", "port", "ipv6-port", "chain", "no-headers"],
)
def test_forwarded_requests_the_server_uses_never_warn(
    tmp_path: Path,
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
    proxies: str,
    peer: tuple[str, int],
    headers: dict[str, str],
) -> None:
    env = {**LAN, "TRUSTED_PROXIES": proxies}
    with restored_logging(), serve(tmp_path, clock, env=env) as running:
        for _ in range(2):
            assert from_peer(running, peer, "GET", "/api/health", headers).status_code == 200
    assert ignored_warnings(caplog) == [] and proxy_warnings(caplog) == []


@pytest.mark.parametrize(
    "headers",
    [{"x-forwarded-for": "203.0.113.7"}, {"x-forwarded-proto": "https"}],
    ids=["for", "proto"],
)
def test_forwarded_requests_from_an_untrusted_peer_warn_once_naming_it(
    tmp_path: Path, clock: FakeClock, caplog: pytest.LogCaptureFixture, headers: dict[str, str]
) -> None:
    with restored_logging(), serve(tmp_path, clock, env=LAN) as running:
        for _ in range(2):
            assert from_peer(running, STRANGER, "GET", "/api/health", headers).status_code == 200
    [record] = ignored_warnings(caplog)
    assert record.levelno == logging.WARNING
    assert f"a request from {STRANGER[0]} carried forwarding headers" in record.getMessage()
    assert "add it to TRUSTED_PROXIES" in record.getMessage()
    assert "203.0.113.7" not in caplog.text and proxy_warnings(caplog) == []


def test_the_proxy_warning_carries_no_header_values(
    server: Server, caplog: pytest.LogCaptureFixture
) -> None:
    headers = {
        "x-forwarded-for": "203.0.113.77",
        "cookie": f"session={SENTINEL_TOKEN}",
        "x-api-key": SENTINEL_TOKEN,
    }
    server.http.get("/api/system", headers=headers)
    [record] = proxy_warnings(caplog)
    assert SENTINEL_TOKEN not in record.getMessage() and "203.0.113.77" not in record.getMessage()
    assert SENTINEL_TOKEN not in caplog.text
    assert server.token and server.token not in caplog.text


REFUSED = "refused host="


def through_host_check(check: middleware.HostCheck, host: bytes | None) -> int:
    """The status HostCheck answers one GET with; the app behind it answers 204."""
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "raw_path": b"/",
        "query_string": b"",
        "root_path": "",
        "scheme": "http",
        "server": ("127.0.0.1", 8000),
        "headers": [] if host is None else [(b"host", host)],
    }
    sent: list[Message] = []

    async def receive() -> Message:
        return {"type": "http.request", "body": b""}

    async def send(message: Message) -> None:
        sent.append(message)

    asyncio.run(check(scope, receive, send))
    return int(sent[0]["status"])


async def no_content(scope: ASGIScope, receive: Receive, send: Send) -> None:
    await send({"type": "http.response.start", "status": 204, "headers": []})
    await send({"type": "http.response.body", "body": b""})


def refused_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and REFUSED in r.getMessage()
    ]


def test_a_refused_host_is_logged_once_per_name_and_an_allowed_one_never(
    caplog: pytest.LogCaptureFixture,
) -> None:
    check = middleware.HostCheck(no_content, allowed_hosts=["127.0.0.1", "archive.example"])
    hosts = [b"evil.example", b"127.0.0.1:8000", b"evil.example", b"archive.example", None]
    assert [through_host_check(check, host) for host in hosts] == [400, 204, 400, 204, 400]
    assert refused_lines(caplog) == [
        "refused host=evil.example: add the name to ALLOWED_HOSTS if this server is reached by it",
        "refused host=(none): add the name to ALLOWED_HOSTS if this server is reached by it",
    ]


def test_with_any_host_allowed_nothing_is_refused_or_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    check = middleware.HostCheck(no_content, allowed_hosts=["*"])
    assert through_host_check(check, b"evil.example") == 204
    assert refused_lines(caplog) == []


def test_a_refused_host_is_shown_escaped_and_cut(caplog: pytest.LogCaptureFixture) -> None:
    check = middleware.HostCheck(no_content, allowed_hosts=["127.0.0.1"])
    long_name = b"a" * (middleware.SHOWN_HOST_CHARS + 50)
    exact_name = b"b" * middleware.SHOWN_HOST_CHARS
    for host in (b"evil\x1b[2J\n.example \xe9", long_name, exact_name):
        assert through_host_check(check, host) == 400
    shown = [line.removeprefix(REFUSED).split(": add")[0] for line in refused_lines(caplog)]
    assert shown == [
        "evil\\x1b[2J\\x0a.example\\x20\\xe9",
        "a" * middleware.SHOWN_HOST_CHARS + "...",
        "b" * middleware.SHOWN_HOST_CHARS,
    ]


def test_refused_hosts_share_one_budget_of_ten_lines(
    caplog: pytest.LogCaptureFixture,
) -> None:
    check = middleware.HostCheck(no_content, allowed_hosts=["127.0.0.1"])
    names = [f"evil{n}.example".encode() for n in range(13)]
    for host in [*names, names[0]]:
        assert through_host_check(check, host) == 400
    lines = refused_lines(caplog)
    assert len(lines) == 10
    assert "host=evil9.example" in lines[-1]


def test_a_refused_host_past_the_remembered_names_is_logged_again(
    caplog: pytest.LogCaptureFixture,
) -> None:
    check = middleware.HostCheck(no_content, allowed_hosts=["127.0.0.1"])
    check.refused = {f"seen{n}.example" for n in range(32)}
    for _ in range(2):
        assert through_host_check(check, b"late.example") == 400
    assert len(refused_lines(caplog)) == 2


def test_the_app_logs_the_host_it_refuses(server: Server, caplog: pytest.LogCaptureFixture) -> None:
    assert server.http.get("/api/system", headers={"host": "evil.example"}).status_code == 400
    assert server.http.get("/api/system").status_code == 200
    assert [line.split(":")[0] for line in refused_lines(caplog)] == ["refused host=evil.example"]
