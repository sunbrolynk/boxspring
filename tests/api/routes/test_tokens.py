# Standard library
from datetime import UTC, datetime, timedelta

# Third party
import httpx
import pytest
from sqlalchemy import Engine

from app.db.app_models import as_text

# Internal
from app.services.auth import credentials
from app.services.auth.credentials import TokenRequest
from app.services.auth.scopes import SCOPE_WORDS, Scope
from tests.api.routes.test_account import (
    ACCOUNT_CHANGED,
    changed_meanwhile_lines,
    enrol,
    race_after_reauthenticate,
)
from tests.api.test_scopes import EXPECTED
from tests.conftest import SENTINEL_SEED, code
from tests.support import OWNER_PASSWORD, SHAPE_BODY, Server, cookie, log_in, session_of

PATH_VALUES = {"{run_id}": "999", "{session_id}": "999", "{token_id}": "999"}
FIXED = datetime(2026, 12, 28, 9, 30, tzinfo=UTC)


def concrete(path: str) -> str:
    for name, value in PATH_VALUES.items():
        path = path.replace(name, value)
    return path


def bearer(engine: Engine, scope: Scope) -> dict[str, str]:
    secret, _row = credentials.create_token(
        engine,
        1,
        TokenRequest(f"{scope.word} script", scope),
        via="test",
    )
    return {"Authorization": f"Bearer {secret}"}


@pytest.mark.parametrize("scope", list(Scope), ids=[s.word for s in Scope])
def test_each_token_scope_reaches_exactly_the_routes_its_scope_allows(
    browser: Server, scope: Scope
) -> None:
    headers = bearer(browser.engine, scope)
    wrong: list[str] = []
    for (method, path), rule in EXPECTED.items():
        # A body no route accepts: whatever gets past the access rule stops at validation.
        response = browser.http.request(
            method, concrete(path), headers=headers, json={"unknown_field": [1]}
        )
        if rule is None:
            allowed = True
        else:
            needed, session_only = rule
            allowed = not session_only and scope >= needed
        refused = response.status_code in (401, 403)
        if refused == allowed:
            wrong.append(f"{method} {path} -> {response.status_code}")
        if refused:
            assert response.status_code == 403, f"{method} {path}"
    assert wrong == []


def test_a_signed_in_session_reaches_every_route(browser: Server) -> None:
    secret = session_of(log_in(browser.http))
    for method, path in EXPECTED:
        if (method, path) in {("DELETE", "/api/session"), ("DELETE", "/api/sessions")}:
            continue  # each would end the session the loop goes on with
        response = browser.http.request(
            method, concrete(path), headers=cookie(secret), json={"unknown_field": [1]}
        )
        assert response.status_code not in (401, 403), f"{method} {path}"


@pytest.fixture
def session(browser: Server) -> dict[str, str]:
    return cookie(session_of(log_in(browser.http)))


def create(browser: Server, session: dict[str, str], **body: object) -> httpx.Response:
    response: httpx.Response = browser.http.post(
        "/api/tokens", headers=session, json={"name": "s", **body}
    )
    return response


def test_an_admin_token_needs_the_right_current_password(
    browser: Server, session: dict[str, str]
) -> None:
    missing = create(browser, session, scope="admin")
    wrong = create(browser, session, scope="admin", current_password="not my password")
    assert missing.status_code == 403
    assert wrong.status_code == 403
    assert wrong.json() == {"detail": "the current password is wrong"}
    right = create(browser, session, scope="admin", current_password=OWNER_PASSWORD)
    assert right.status_code == 201
    assert right.json()["scope"] == "admin"
    assert create(browser, session, scope="run").status_code == 201


def test_wrong_current_passwords_for_an_admin_token_are_throttled(
    browser: Server, session: dict[str, str]
) -> None:
    for _ in range(5):
        response = create(browser, session, scope="admin", current_password="nope nope")
        assert response.status_code == 403
    throttled = create(browser, session, scope="admin", current_password=OWNER_PASSWORD)
    assert throttled.status_code == 429
    assert throttled.headers["retry-after"] == "1"
    browser.clock.now += 1
    right = create(browser, session, scope="admin", current_password=OWNER_PASSWORD)
    assert right.status_code == 201


def test_a_new_tokens_answer_is_its_list_entry_plus_the_secret(
    browser: Server, session: dict[str, str]
) -> None:
    created = create(browser, session, scope="run", expires_days=7)
    assert created.status_code == 201
    entry = created.json()
    secret = entry.pop("token")
    listed = browser.http.get("/api/tokens", headers=session).json()["tokens"][-1]
    assert list(entry.items()) == list(listed.items())
    assert (entry["last_used_at"], entry["revoked_at"]) == (None, None)
    assert secret.startswith(entry["display_prefix"])


def test_a_new_token_is_shown_once_expires_in_90_days_and_the_list_never_shows_it(
    browser: Server, session: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(credentials, "now", lambda: FIXED)
    created = create(browser, session, scope="read").json()
    secret = created["token"]
    assert secret.startswith("bxs_") and len(secret) == 47
    assert created["expires_at"] == as_text(FIXED + timedelta(days=90))
    listed = browser.http.get("/api/tokens", headers=session)
    assert listed.status_code == 200
    assert secret not in listed.text and "token_hash" not in listed.text
    names = [(t["name"], t["scope"]) for t in listed.json()["tokens"]]
    assert names == [("tests", "admin"), ("s", "read")]
    who = browser.http.get("/api/session", headers={"Authorization": f"Bearer {secret}"})
    assert who.json()["scope"] == "read"


@pytest.mark.parametrize(("days", "status"), [(0, 422), (1, 201), (3650, 201), (3651, 422)])
def test_expires_days_is_1_to_3650(
    browser: Server, session: dict[str, str], days: int, status: int
) -> None:
    response = create(browser, session, scope="read", expires_days=days)
    assert response.status_code == status


@pytest.mark.parametrize("scope", ["owner", "ADMIN", "", None])
def test_an_unknown_scope_is_refused(
    browser: Server, session: dict[str, str], scope: object
) -> None:
    assert create(browser, session, scope=scope).status_code == 422


def test_revoking_a_token_takes_effect_on_the_next_request_and_twice_is_404(
    browser: Server, session: dict[str, str]
) -> None:
    token = bearer(browser.engine, Scope.READ)
    assert browser.http.get("/api/system", headers=token).status_code == 200
    assert browser.http.delete("/api/tokens/3", headers=session).status_code == 204
    assert browser.http.get("/api/system", headers=token).status_code == 401
    assert browser.http.delete("/api/tokens/3", headers=session).status_code == 404
    listed = browser.http.get("/api/tokens", headers=session).json()["tokens"]
    assert [t["revoked_at"] is not None for t in listed] == [False, True]


def test_a_session_id_is_not_a_token_to_revoke(browser: Server, session: dict[str, str]) -> None:
    # Row 2 is the session itself.
    assert browser.http.delete("/api/tokens/2", headers=session).status_code == 404
    assert browser.http.get("/api/session", headers=session).status_code == 200


def test_the_openapi_schema_lists_exactly_the_scope_words_in_their_order(
    browser: Server, session: dict[str, str]
) -> None:
    schema = browser.http.get("/api/openapi.json", headers=session).json()
    scope = schema["components"]["schemas"]["TokenBody"]["properties"]["scope"]
    assert (scope["type"], scope["enum"]) == ("string", list(SCOPE_WORDS))


def test_with_two_factor_on_an_admin_token_needs_a_code_and_narrower_ones_do_not(
    browser: Server, wall: None
) -> None:
    seed, _codes, confirmed = enrol(browser, session_of(log_in(browser.http)))
    session = cookie(session_of(confirmed))
    missing = create(browser, session, scope="admin", current_password=OWNER_PASSWORD)
    assert (missing.status_code, missing.json()["code"]) == (403, "CODE_REQUIRED")
    for scope in ("read", "run"):
        assert create(browser, session, scope=scope).status_code == 201
    right = create(
        browser, session, scope="admin", current_password=OWNER_PASSWORD, code=code(1, seed)
    )
    assert right.status_code == 201


@pytest.mark.parametrize("name", ["   ", "\t", "a\tb"])
def test_a_refused_token_name_never_uses_up_the_code(
    browser: Server, wall: None, name: str
) -> None:
    seed, _codes, confirmed = enrol(browser, session_of(log_in(browser.http)))
    session = cookie(session_of(confirmed))
    before = browser.sql("SELECT totp_last_step FROM app_user")
    body = {"scope": "admin", "current_password": OWNER_PASSWORD, "code": code(1, seed)}
    assert create(browser, session, **body, name=name).status_code == 422
    assert browser.sql("SELECT totp_last_step FROM app_user") == before
    assert create(browser, session, **body, name="named").status_code == 201


@pytest.mark.parametrize(("length", "status"), [(64, 201), (65, 422)])
def test_a_token_name_is_at_most_64_characters_and_the_schema_says_so(
    browser: Server, session: dict[str, str], length: int, status: int
) -> None:
    response = create(browser, session, scope="read", name="x" * length)
    assert response.status_code == status
    if status == 422:
        assert [e["type"] for e in response.json()["detail"]] == ["string_too_long"]


@pytest.mark.parametrize(("length", "status"), [(64, 403), (65, 422)])
def test_an_admin_token_code_is_at_most_64_characters(
    browser: Server, wall: None, length: int, status: int
) -> None:
    _seed, _codes, confirmed = enrol(browser, session_of(log_in(browser.http)))
    response = create(
        browser,
        cookie(session_of(confirmed)),
        scope="admin",
        current_password=OWNER_PASSWORD,
        code="A" * length,
    )
    assert response.status_code == status
    assert "A" * length not in response.text


@pytest.mark.parametrize(
    ("column", "value"), [("totp_secret", SENTINEL_SEED), ("password_hash", "raced")]
)
def test_an_admin_token_racing_an_account_change_is_403_and_never_written(
    browser: Server,
    session: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    column: str,
    value: str,
) -> None:
    count = "SELECT count(*) FROM app_token WHERE kind = 'token'"
    before = browser.sql(count)
    race_after_reauthenticate(browser, monkeypatch, column, value)
    response = create(browser, session, scope="admin", current_password=OWNER_PASSWORD)
    assert (response.status_code, response.json()) == (403, ACCOUNT_CHANGED)
    assert browser.sql(count) == before
    assert changed_meanwhile_lines(caplog) == [
        "change refused reason=changed_meanwhile action=create_admin_token user_id=1"
    ]
    assert SENTINEL_SEED not in caplog.text
    for scope in ("read", "run"):
        assert create(browser, session, scope=scope).status_code == 201


def test_a_bearer_credential_from_before_the_rename_still_signs_in(browser: Server) -> None:
    legacy = "nha_" + SHAPE_BODY
    credentials.create_token(browser.engine, 1, TokenRequest("old script", Scope.READ), via="test")
    browser.sql(
        "UPDATE app_token SET token_hash = ? WHERE name = 'old script'", credentials.digest(legacy)
    )
    who = browser.http.get("/api/session", headers={"Authorization": f"Bearer {legacy}"})
    assert (who.status_code, who.json()["scope"]) == (200, "read")
    unknown = "nha_" + SHAPE_BODY[::-1]
    response = browser.http.get("/api/session", headers={"Authorization": f"Bearer {unknown}"})
    assert response.status_code == 401
