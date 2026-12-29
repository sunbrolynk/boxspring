"""The operation lines API writes get from the gate: named for the route, carrying who asked
and how it ended."""

# Standard library
import asyncio
import importlib
import logging
import re
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

# Third party
import pytest
from fastapi.routing import iter_route_contexts
from sqlalchemy.exc import OperationalError
from starlette.types import Message, Receive, Send
from starlette.types import Scope as ASGIScope

# Internal
from app.api import middleware
from app.core.logging import budget, configure_logging, current_actor, current_op, current_request
from app.services import settings as settings_module
from app.services.auth.errors import BusyError
from tests.api.test_middleware import no_content, refused_lines, through_host_check
from tests.conftest import FakeClock
from tests.core.logging.conftest import lines
from tests.support import Server, cookie, log_in, restored_logging, serve, session_of

UNSAFE = {"POST", "PUT", "PATCH", "DELETE"}
PUBLIC_WRITES = {("POST", "/api/setup"), ("POST", "/api/session")}
SENTINEL_FIELD = "SENTINELfield9d"
JANUARY = 1_768_478_400.0  # 2026-01-15T12:00:00Z
JULY = 1_784_116_800.0  # 2026-07-15T12:00:00Z
OFFSET = re.compile(r"^[+-]\d\d:\d\d$")


class Lines(logging.Handler):
    """Every line with the request, op and actor it was logged under."""

    def __init__(self) -> None:
        super().__init__()
        self.seen: list[SimpleNamespace] = []

    def emit(self, record: logging.LogRecord) -> None:
        op = current_op.get()
        self.seen.append(
            SimpleNamespace(
                name=record.name,
                level=record.levelno,
                message=record.getMessage(),
                op=op and op.id,
                actor=current_actor.get(),
                req=current_request.get(),
            )
        )

    def operations(self) -> list[SimpleNamespace]:
        return [line for line in self.seen if line.name == "app.operation"]


@pytest.fixture
def seen() -> Iterator[Lines]:
    handler = Lines()
    logging.getLogger().addHandler(handler)
    yield handler
    logging.getLogger().removeHandler(handler)


def unsafe_routes(server: Server) -> list[tuple[str, str, str]]:
    """(method, path with every parameter 1, route name) for each write a route answers."""
    found = []
    for route in iter_route_contexts(server.app.routes):
        for method in sorted((route.methods or set()) & UNSAFE):
            assert route.path is not None and route.name is not None
            found.append((method, re.sub(r"\{[^}]+\}", "1", route.path), route.name))
    # Token 1 is the one these requests carry, so revoking it goes last.
    return sorted(found, key=lambda entry: entry[1] == "/api/tokens/1")


def read_routes(server: Server) -> list[str]:
    return [
        re.sub(r"\{[^}]+\}", "1", route.path)
        for route in iter_route_contexts(server.app.routes)
        if route.path is not None and "GET" in (route.methods or set())
    ]


def pair(seen: Lines, name: str) -> tuple[SimpleNamespace, SimpleNamespace]:
    start, end = seen.operations()
    assert start.message == f"{name} start"
    assert end.message.startswith(f"{name} end outcome=")
    assert start.op == end.op and start.op is not None
    return start, end


def outcome(status: int) -> str:
    return "success" if status < 400 else "refused" if status < 500 else "failed"


def test_every_write_a_route_answers_gets_one_start_and_one_end_line(
    server: Server, seen: Lines
) -> None:
    routes = unsafe_routes(server)
    assert {method for method, _path, _name in routes} == UNSAFE
    assert PUBLIC_WRITES <= {(method, path) for method, path, _name in routes}
    for method, path, name in routes:
        seen.seen.clear()
        status = server.http.request(method, path, json={}).status_code
        if (method, path) in PUBLIC_WRITES:
            [end] = seen.operations()
            assert end.message.startswith(f"{name} end outcome=")
        else:
            _start, end = pair(seen, name)
        assert f" outcome={outcome(status)} " in end.message, (method, path, end.message)
        assert re.search(rf" status={status}( |$)", end.message), (method, path, end.message)


def test_no_read_gets_an_operation_and_a_write_to_the_same_path_does(
    server: Server, seen: Lines
) -> None:
    paths = read_routes(server)
    assert "/api/runs" in paths and "/api/settings" in paths
    for path in paths:
        server.http.get(path)
    assert seen.operations() == []
    server.http.post("/api/runs", json={"kind": "metadata", "ids": [300000]})
    pair(seen, "create_run")


def test_a_request_that_does_not_validate_is_refused_without_naming_its_fields(
    server: Server, seen: Lines
) -> None:
    body = {"kind": "metadata", "ids": [300000], SENTINEL_FIELD: 1}
    assert server.http.post("/api/runs", json=body).status_code == 422
    _start, end = pair(seen, "create_run")
    assert end.level == logging.INFO
    assert ' reason="invalid request"' in end.message and " status=422" in end.message
    assert not [line for line in seen.seen if SENTINEL_FIELD in line.message]


def test_a_domain_refusal_ends_refused_with_its_own_words(server: Server, seen: Lines) -> None:
    assert server.http.post("/api/runs/999/cancel").status_code == 404
    _start, end = pair(seen, "cancel_run")
    assert ' reason="run 999 not found" status=404' in end.message
    done = server.add_run("done", finished_at="2026-12-26T00:01:00+00:00")
    seen.seen.clear()
    assert server.http.post(f"/api/runs/{done}/cancel").status_code == 409
    _start, end = pair(seen, "cancel_run")
    assert f' reason="run {done} is done" status=409' in end.message


def test_a_body_cut_off_at_the_cap_ends_refused_by_its_status(server: Server, seen: Lines) -> None:
    def chunks() -> Iterator[bytes]:
        yield b'{"kind": "metadata", "tags": ["'
        yield b"x" * 1024 * 1024
        yield b'"]}'

    response = server.http.post(
        "/api/runs", content=chunks(), headers={"content-type": "application/json"}
    )
    assert response.status_code == 413
    _start, end = pair(seen, "create_run")
    assert end.message.endswith(' status=413 reason="status 413"')


@pytest.mark.parametrize(
    "error",
    [
        BusyError("SENTINEL busy"),
        OperationalError("INSERT", {}, Exception("database is locked")),
    ],
)
def test_a_server_side_failure_ends_failed_not_refused(
    server: Server, seen: Lines, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    def broken(*_args: object) -> dict[str, Any]:
        raise error

    monkeypatch.setattr(server.runtime, "enqueue", broken)
    assert server.http.post("/api/runs", json={"kind": "metadata", "ids": [1]}).status_code == 503
    _start, end = pair(seen, "create_run")
    assert end.level == logging.WARNING
    assert end.message.endswith(' status=503 reason="status 503"')


def test_a_route_that_raises_ends_failed_with_the_error_type(
    server: Server, seen: Lines, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_args: object) -> dict[str, Any]:
        raise RuntimeError("unexpected")

    monkeypatch.setattr(server.runtime, "enqueue", broken)
    with pytest.raises(RuntimeError):
        server.http.post("/api/runs", json={"kind": "metadata", "ids": [1]})
    _start, end = pair(seen, "create_run")
    assert end.level == logging.WARNING
    assert "outcome=failed " in end.message and end.message.endswith(" error_type=RuntimeError")


def watch_enqueue(server: Server, monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    """What the sync endpoint behind POST /api/runs sees of the request's context."""
    calls: list[tuple[Any, ...]] = []
    real = server.runtime.enqueue

    def watched(*args: Any) -> dict[str, Any]:
        op = current_op.get()
        calls.append((current_actor.get(), current_request.get(), op and op.id))
        return real(*args)

    monkeypatch.setattr(server.runtime, "enqueue", watched)
    return calls


def test_a_token_writes_as_that_token_down_to_the_endpoint(
    server: Server, seen: Lines, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = watch_enqueue(server, monkeypatch)
    server.http.post("/api/runs", json={"kind": "metadata", "ids": [300000]})
    start, end = pair(seen, "create_run")
    assert start.actor == end.actor == "token:1"
    assert calls == [("token:1", start.req, start.op)]


def test_a_read_carries_its_caller_down_to_the_endpoint_with_no_operation(
    server: Server, seen: Lines, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str | None] = []
    real = server.runtime.runs

    def watched(*args: Any) -> list[dict[str, Any]]:
        calls.append(current_actor.get())
        return real(*args)

    monkeypatch.setattr(server.runtime, "runs", watched)
    assert server.http.get("/api/runs").status_code == 200
    assert calls == ["token:1"]
    assert seen.operations() == []


def test_a_session_writes_as_its_user_down_to_the_endpoint(
    browser: Server, seen: Lines, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = session_of(log_in(browser.http))
    calls = watch_enqueue(browser, monkeypatch)
    seen.seen.clear()
    browser.http.post(
        "/api/runs", json={"kind": "metadata", "ids": [300000]}, headers=cookie(secret)
    )
    start, end = pair(seen, "create_run")
    assert start.actor == end.actor == "user:1"
    assert calls == [("user:1", start.req, start.op)]


def test_a_public_write_has_no_actor(browser: Server, seen: Lines) -> None:
    log_in(browser.http, "a wrong password")
    [end] = seen.operations()
    assert end.message.startswith("log_in end outcome=refused ")
    assert end.actor is None


def test_each_request_has_its_own_id_shared_by_all_its_lines(
    server: Server, seen: Lines, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = watch_enqueue(server, monkeypatch)
    for gallery in (300000, 300001):
        server.http.post("/api/runs", json={"kind": "metadata", "ids": [gallery]})
    ids = [req for _actor, req, _op in calls]
    assert len(set(ids)) == 2 and None not in ids
    for req in ids:
        assert len([line for line in seen.operations() if line.req == req]) == 2
    assert current_request.get() is None


def test_the_request_id_is_gone_once_the_request_is_answered() -> None:
    inside: list[str | None] = []

    async def app(scope: ASGIScope, receive: Receive, send: Send) -> None:
        inside.append(current_request.get())
        await no_content(scope, receive, send)

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(_message: Message) -> None:
        return None

    async def one_request() -> str | None:
        guard = middleware.Guard(app, access_log=False, trusted_proxies=())
        scope = {"type": "http", "method": "GET", "path": "/api/system", "headers": []}
        await guard(scope, receive, send)
        return current_request.get()

    assert asyncio.run(one_request()) is None
    assert len(inside) == 1 and re.fullmatch(r"[0-9a-f]{8}", inside[0] or "")


async def silent(_scope: ASGIScope, _receive: Receive, _send: Send) -> None:
    return None


@pytest.mark.parametrize(
    ("app", "ending"),
    [
        (silent, ' outcome=failed status=0 reason="no response started"'),
        (no_content, " outcome=success status=204"),
    ],
)
def test_a_write_answered_with_no_response_at_all_ends_failed(
    seen: Lines,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    app: Any,
    ending: str,
) -> None:
    caplog.set_level(logging.INFO, logger="app.operation")
    monkeypatch.setattr(middleware, "_write_route", lambda _scope: "create_run")

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(_message: Message) -> None:
        return None

    scope = {"type": "http", "method": "POST", "path": "/api/runs", "headers": []}
    asyncio.run(middleware.WriteOperation(app)(scope, receive, send))
    [end] = seen.operations()
    assert re.sub(r" duration_ms=\d+", "", end.message) == "create_run end" + ending


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_writes_without_a_credential_spend_one_budget_and_reads_none(
    browser: Server, seen: Lines, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = Clock()
    monkeypatch.setattr(budget, "_budget", budget.WarningBudget(clock))
    assert browser.http.get("/api/settings").status_code == 401
    for _ in range(12):
        assert browser.http.patch("/api/settings", json={}).status_code == 401
    refused = [line for line in seen.seen if line.message.startswith("refused write")]
    assert len(refused) == 10
    assert {(line.name, line.level) for line in refused} == {("app.auth", logging.WARNING)}
    assert seen.operations() == []
    clock.now += 600
    seen.seen.clear()
    browser.http.patch("/api/settings", json={})
    assert [line.message for line in seen.seen if line.name == "app.auth"][:2] == [
        "suppressed 2 refused write warnings",
        "refused write without a valid credential method=PATCH path=/api/settings",
    ]


def test_a_refused_host_is_logged_once_and_a_new_name_past_the_cap_every_time(
    tmp_path: Path,
) -> None:
    with restored_logging():
        configure_logging(False, tmp_path / "log")
        check = middleware.HostCheck(no_content, allowed_hosts=["127.0.0.1"])
        check.refused = {f"seen{n}.example" for n in range(31)}
        for host in (b"last.example", b"last.example", b"over.example", b"over.example"):
            assert through_host_check(check, host) == 400
    for name in ("security.log", "server.log"):
        found = re.findall(r"refused host=(\S+?):", "\n".join(lines(tmp_path / "log" / name)))
        assert found == ["last.example", "over.example", "over.example"], name


def zone_of(server: Server) -> dict[str, str]:
    response = server.http.get("/api/system")
    assert response.status_code == 200
    zone: dict[str, str] = response.json()["timezone"]
    return zone


@pytest.fixture
def at(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The moment the settings service reads as now."""
    moment = SimpleNamespace(now=JANUARY)
    clock = SimpleNamespace(time=lambda: moment.now, strftime=time.strftime)
    monkeypatch.setattr(settings_module, "time", clock)
    return moment


@pytest.mark.parametrize("variable", ["TZ", "TIMEZONE"])
def test_the_system_view_names_a_zone_from_the_environment_with_its_offset_now(
    tmp_path: Path, clock: FakeClock, at: SimpleNamespace, variable: str
) -> None:
    with restored_logging(), serve(tmp_path, clock, env={variable: "America/New_York"}) as server:
        assert zone_of(server) == {
            "name": "America/New_York",
            "source": "env",
            "utc_offset": "-05:00",
        }
        at.now = JULY
        assert zone_of(server)["utc_offset"] == "-04:00"


def test_the_system_view_follows_a_stored_zone_and_the_system_one(
    server: Server, at: SimpleNamespace
) -> None:
    system = zone_of(server)
    assert system["source"] == "system" and system["name"]
    assert OFFSET.match(system["utc_offset"])
    assert server.http.patch("/api/settings", json={"TIMEZONE": "Asia/Kolkata"}).status_code == 200
    assert zone_of(server) == {"name": "Asia/Kolkata", "source": "stored", "utc_offset": "+05:30"}
    assert server.http.patch("/api/settings", json={"TIMEZONE": ""}).status_code == 200
    assert zone_of(server)["source"] == "system"


def test_the_system_view_needs_a_credential(browser: Server) -> None:
    response = browser.http.get("/api/system")
    assert response.status_code == 401
    assert "timezone" not in response.text


operation_module = importlib.import_module("app.core.logging.operation")


@pytest.mark.parametrize(("held", "slow"), [(2.0, False), (2.001, True)])
def test_only_a_write_over_two_seconds_ends_with_a_slow_warning(
    server: Server, seen: Lines, monkeypatch: pytest.MonkeyPatch, held: float, slow: bool
) -> None:
    moment = SimpleNamespace(now=0.0)
    monkeypatch.setattr(operation_module, "time", SimpleNamespace(monotonic=lambda: moment.now))
    real = server.runtime.enqueue

    def slow_enqueue(*args: Any) -> dict[str, Any]:
        moment.now += held
        return real(*args)

    monkeypatch.setattr(server.runtime, "enqueue", slow_enqueue)
    server.http.post("/api/runs", json={"kind": "metadata", "ids": [300000]})
    _start, end = pair(seen, "create_run")
    assert (end.level == logging.WARNING) is slow
    assert end.message.endswith(" slow=true") is slow


def test_a_successful_sign_in_writes_one_end_line_and_no_start(
    browser: Server, seen: Lines
) -> None:
    assert log_in(browser.http).status_code == 204
    [end] = [line for line in seen.operations() if line.message.startswith("log_in ")]
    assert end.level == logging.INFO
    assert end.message.startswith("log_in end outcome=success ")


def test_a_flood_of_wrong_sign_ins_spends_one_budget_and_is_counted_next_window(
    browser: Server, seen: Lines, clock: FakeClock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """security.log keeps its own ten sign-in refusals a window and server.log's operation
    lines their own ten; each summary counts only its own kind and goes where its kind goes."""
    window = Clock()
    monkeypatch.setattr(budget, "_budget", budget.WarningBudget(window))
    configure_logging(False, tmp_path / "log")
    logging.getLogger().addHandler(seen)

    def attempt(wait: bool) -> int:
        if wait:
            clock.now += 3600  # past every throttle delay, so the password is checked
        return log_in(browser.http, "a wrong password").status_code

    statuses = [attempt(wait=True) for _ in range(12)]
    statuses.append(attempt(wait=False))
    while statuses[-1] != 429:
        statuses.append(attempt(wait=False))
    auth_events, op_events = statuses.count(401), len(statuses)
    assert auth_events >= 12 and set(statuses) == {401, 429}

    def auth_lines() -> list[str]:
        return [line.message for line in seen.seen if line.message.startswith("login failed ")]

    def op_lines() -> list[str]:
        return [line.message for line in seen.operations() if line.message.startswith("log_in ")]

    assert len(auth_lines()) == 10
    assert len(op_lines()) == 10
    assert all(line.startswith("log_in end outcome=refused ") for line in op_lines())

    window.now += 600
    seen.seen.clear()
    assert attempt(wait=False) == 429
    assert [line.message for line in seen.seen if line.message.startswith("suppressed ")] == [
        f"suppressed {op_events - 10} refused public write warnings"
    ]
    [summary] = [line for line in seen.seen if line.message.startswith("suppressed ")]
    assert summary.name == "app.operation"
    assert attempt(wait=True) == 401
    summaries = [line for line in seen.seen if line.message.startswith("suppressed ")]
    assert [(line.name, line.message) for line in summaries[1:]] == [
        ("app.auth", f"suppressed {auth_events - 10} refused sign-in warnings")
    ]
    security = (tmp_path / "log" / "security.log").read_text(encoding="utf-8")
    server_log = (tmp_path / "log" / "server.log").read_text(encoding="utf-8")
    assert f"suppressed {auth_events - 10} refused sign-in warnings" in security
    assert "refused public write" not in security
    assert f"suppressed {op_events - 10} refused public write warnings" in server_log


def test_a_refused_host_met_with_the_budget_spent_is_logged_once_the_window_passes(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = Clock()
    monkeypatch.setattr(budget, "_budget", budget.WarningBudget(clock))
    check = middleware.HostCheck(no_content, allowed_hosts=["127.0.0.1"])
    for n in range(10):
        through_host_check(check, f"evil{n}.example".encode())
    through_host_check(check, b"late.example")
    assert "late.example" not in check.refused
    assert not [line for line in refused_lines(caplog) if "late.example" in line]
    clock.now += 600
    through_host_check(check, b"late.example")
    through_host_check(check, b"late.example")
    late = [line for line in refused_lines(caplog) if "host=late.example" in line]
    assert len(late) == 1 and "late.example" in check.refused
