# Standard library
from collections.abc import Iterator
from typing import Any

# Third party
import httpx
import pytest
from fastapi import routing
from fastapi.exceptions import ResponseValidationError
from pydantic import TypeAdapter, ValidationError

# Internal
from app.api.routes.health.schemas import Healthy, Unhealthy
from app.api.schemas import Answer
from app.main import build_api
from app.services.runs import store
from tests.api.routes.test_account import TOTP, post
from tests.api.routes.test_logs import SERVER_LINES, make
from tests.conftest import code
from tests.galleries import add_gallery
from tests.support import OWNER_PASSWORD, Server, cookie, log_in, session_of

# The untyped serialisation of a returned dict, which a response model must leave unchanged.
UNTYPED = TypeAdapter(dict[str, Any])
Seen = list[tuple[str, Any]]
# A queued run as the API shows it, written by Server.add_run.
RUN = {
    "id": 1,
    "kind": "download",
    "trigger": "api",
    "status": "queued",
    "source": {"ids": [300000]},
    "options": {},
    "ids_total": 0,
    "saved": 0,
    "skipped": 0,
    "not_found": 0,
    "failed": 0,
    "truncated": False,
    "queued_at": "2026-12-26T00:00:00+00:00",
    "started_at": None,
    "finished_at": None,
    "error": None,
}


@pytest.fixture
def seen(monkeypatch: pytest.MonkeyPatch) -> Seen:
    """Each typed answer's route name and the value it returned, before the model saw it."""
    calls: Seen = []
    real = routing.serialize_response

    async def recording(**kwargs: Any) -> Any:
        calls.append((kwargs["endpoint_ctx"]["function"], kwargs["response_content"]))
        return await real(**kwargs)

    monkeypatch.setattr(routing, "serialize_response", recording)
    return calls


class Check:
    """Asserts an answer is byte for byte the untyped serialisation of what its route returned."""

    def __init__(self, server: Server, seen: Seen) -> None:
        self.server = server
        self.seen = seen
        self.names: set[str] = set()

    def __call__(self, name: str, response: httpx.Response) -> Any:
        assert response.is_success, response.text
        returned_by, returned = self.seen[-1]
        assert returned_by == name
        assert response.content == UNTYPED.dump_json(returned)
        self.names.add(name)
        return response.json()


@pytest.fixture
def check(browser: Server, seen: Seen, wall: None) -> Iterator[Check]:
    yield Check(browser, seen)


def as_token(server: Server) -> dict[str, str]:
    return {"Authorization": f"Bearer {server.token}"}


def runs(check: Check) -> None:
    server, http = check.server, check.server.http
    token = as_token(server)
    created = check(
        "create_run",
        http.post("/api/runs", headers=token, json={"kind": "metadata", "ids": [300000]}),
    )
    assert created["source"] is not None and created["options"] is not None
    assert (created["started_at"], created["finished_at"], created["error"]) == (None, None, None)
    unreadable = server.add_run("failed", options="nope", source="nope", finished_at="2026-12-27")
    server.sql("UPDATE app_run SET error = 'it broke' WHERE id = ?", unreadable)
    shown = check("read_run", http.get(f"/api/runs/{unreadable}", headers=token))
    assert (shown["source"], shown["options"], shown["error"]) == (None, None, "it broke")
    cancelled = check("cancel_run", http.post(f"/api/runs/{created['id']}/cancel", headers=token))
    assert cancelled["finished_at"] is not None
    page = check("list_runs", http.get("/api/runs?limit=1", headers=token))
    assert page["next_before"] == unreadable
    last = check("list_runs", http.get(f"/api/runs?before={unreadable}", headers=token))
    assert last["next_before"] is None


def galleries(check: Check) -> None:
    server, http = check.server, check.server.http
    token = as_token(server)
    database = server.settings.database_path
    add_gallery(database, 1, english=None, upload_date="nonsense", tags=[("artist", "a")])
    add_gallery(database, 2, japanese="日本語", tags=[("tag", "x"), ("language", "english")])
    run_id = server.add_run("running")
    store.add_items(server.engine, run_id, [2, 3], False)
    store.set_item(server.engine, run_id, 3, "failed", "it broke")
    listed = check("list_galleries", http.get("/api/galleries?limit=1", headers=token))
    assert listed["next_cursor"] is not None
    last = check(
        "list_galleries", http.get(f"/api/galleries?cursor={listed['next_cursor']}", headers=token)
    )
    assert (last["items"][0]["title_english"], last["items"][0]["upload_date"]) == (None, None)
    detail = check("read_gallery", http.get("/api/galleries/2", headers=token))
    assert detail["runs"] == [{"run_id": run_id, "status": "pending", "finished_at": None}]
    page = check("list_run_galleries", http.get(f"/api/runs/{run_id}/galleries", headers=token))
    assert [item["gallery"] is None for item in page["items"]] == [False, True]
    check("list_tags", http.get("/api/tags", headers=token))


def logs(check: Check) -> None:
    server, http = check.server, check.server.http
    token = as_token(server)
    run_id = server.add_run("succeeded", finished_at="2026-12-27T00:00:00+00:00")
    make(server, "server.log", b"no prefix on this one\n" + SERVER_LINES)
    make(server, f"runs/{run_id}.log")
    listed = check("list_logs", http.get("/api/logs", headers=token))
    assert {file["path"]: file["run_id"] for file in listed["files"]} == {
        "server.log": None,
        f"runs/{run_id}.log": run_id,
    }
    read = check("read_log", http.get("/api/logs/file?path=server.log", headers=token))
    first, second = read["lines"][:2]
    assert (first["time"], first["level"], first["logger"]) == (None, None, None)
    assert None not in (second["time"], second["level"], second["logger"])


def settings(check: Check) -> None:
    http, token = check.server.http, as_token(check.server)
    check("read_settings", http.get("/api/settings", headers=token))
    check("change_settings", http.patch("/api/settings", headers=token, json={"LIBRARY_SPLIT": 0}))
    check("read_api_key", http.get("/api/settings/nhentai-api-key", headers=token))
    key = http.put("/api/settings/nhentai-api-key", headers=token, json={"key": "SENTINEL"})
    assert check("set_api_key", key)["nhentai_api_key_set"] is True
    cleared = check("clear_api_key", http.delete("/api/settings/nhentai-api-key", headers=token))
    assert cleared["nhentai_api_key_set"] is False


def system(check: Check) -> None:
    check("system", check.server.http.get("/api/system", headers=as_token(check.server)))


def storage(check: Check) -> None:
    server = check.server
    server.settings.library_path.mkdir(parents=True, exist_ok=True)
    server.sql("INSERT INTO app_library_item VALUES (300000, '300000 a.cbz', 5, 0, NULL, 't')")
    answer = check("read_storage", server.http.get("/api/storage", headers=as_token(server)))
    assert answer["library"] == {"galleries": 1, "bytes": 5}
    assert [root["name"] for root in answer["roots"]] == ["library", "database", "logs"]


def setup(check: Check) -> None:
    assert check("setup_state", check.server.http.get("/api/setup")) == {"needed": False}


def accounts(check: Check) -> None:
    server, http = check.server, check.server.http
    secret = session_of(log_in(http))
    assert check("who_am_i", http.get("/api/session", headers=as_token(server)))["kind"] == "token"
    assert check("who_am_i", http.get("/api/session", headers=cookie(secret)))["kind"] == "session"
    check("list_sessions", http.get("/api/sessions", headers=cookie(secret)))
    check("two_factor_state", http.get(TOTP, headers=cookie(secret)))
    seed = check("start_two_factor", post(server, TOTP, secret))["secret"]
    assert check("two_factor_state", http.get(TOTP, headers=cookie(secret)))["pending"] is True
    confirmed = post(
        server, TOTP + "/confirm", secret, current_password=OWNER_PASSWORD, code=code(0, seed)
    )
    codes = check("confirm_two_factor", confirmed)["recovery_codes"]
    replaced = post(
        server,
        "/api/account/recovery-codes",
        session_of(confirmed),
        current_password=OWNER_PASSWORD,
        code=codes[0],
    )
    check("replace_recovery_codes", replaced)


def tokens(check: Check) -> None:
    http = check.server.http
    session = cookie(session_of(log_in(http)))
    made = http.post("/api/tokens", headers=session, json={"name": "a script", "scope": "read"})
    created = check("create_token", made)
    assert created["revoked_at"] is None and created["last_used_at"] is None
    assert http.delete(f"/api/tokens/{created['id']}", headers=session).status_code == 204
    listed = check("list_tokens", http.get("/api/tokens", headers=session))
    revoked = {token["id"]: token["revoked_at"] for token in listed["tokens"]}
    assert revoked[created["id"]] is not None and None in revoked.values()


# Accounts last: once two-factor is on, signing in needs a code.
SCENARIOS = (runs, galleries, logs, settings, system, storage, setup, tokens, accounts)


def typed_routes() -> set[str]:
    return {
        route.name
        for route in routing.iter_route_contexts(build_api().routes)
        if route.name
        and isinstance(route.response_model, type)
        and issubclass(route.response_model, Answer)
    }


def test_every_typed_answer_is_what_its_route_returned_byte_for_byte(check: Check) -> None:
    for scenario in SCENARIOS:
        scenario(check)
    assert check.names == typed_routes()


@pytest.mark.parametrize(
    "returned",
    [
        {**RUN, "surprise": 1},
        {**RUN, "ids_total": "3"},
        {key: value for key, value in RUN.items() if key != "error"},
    ],
    ids=["an extra key", "a number as text", "a missing null"],
)
def test_an_answer_the_model_does_not_describe_fails_instead_of_being_reshaped(
    server: Server, monkeypatch: pytest.MonkeyPatch, returned: dict[str, Any]
) -> None:
    run_id = server.add_run("queued")
    assert server.http.get(f"/api/runs/{run_id}").json() == {**RUN, "id": run_id}
    monkeypatch.setattr(server.runtime, "run", lambda _run_id: returned)
    with pytest.raises(ResponseValidationError):
        server.http.get(f"/api/runs/{run_id}")


def test_the_health_answers_are_the_documented_ones(
    server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    healthy = server.http.get("/api/health")
    assert healthy.status_code == 200
    Healthy.model_validate_json(healthy.content)
    monkeypatch.setattr(server.runtime, "healthy", lambda: False)
    unhealthy = server.http.get("/api/health")
    assert unhealthy.status_code == 503
    Unhealthy.model_validate_json(unhealthy.content)
    with pytest.raises(ValidationError):
        Healthy.model_validate_json(unhealthy.content)
