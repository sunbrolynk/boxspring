# Standard library
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

# Third party
import pytest

# Internal
from app.db.adopt import prepare_database
from app.db.session import write
from app.services.auth import credentials, passwords
from app.services.auth.credentials import SESSION_COOKIE
from tests.api.routes.test_account import enrol
from tests.conftest import FakeClock, code
from tests.support import (
    OWNER,
    OWNER_PASSWORD,
    Server,
    TestClient,
    cookie,
    log_in,
    restored_logging,
    serve,
    session_of,
)

WHOAMI = "/api/session"
LOGIN_FAILED = b'{"detail":"wrong username or password"}'


def derive_calls(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    passwords.dummy_hash()
    calls: list[int] = []
    real = passwords._derive

    def spy(*args: Any) -> bytes:
        calls.append(1)
        return real(*args)

    monkeypatch.setattr(passwords, "_derive", spy)
    return calls


def test_an_unknown_user_and_a_wrong_password_get_byte_identical_answers_for_one_hash_each(
    browser: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = derive_calls(monkeypatch)
    unknown = log_in(browser.http, OWNER_PASSWORD, username="nobody-0c4d")
    assert calls == [1]
    wrong = log_in(browser.http, "not the right password")
    assert calls == [1, 1]
    assert (unknown.status_code, unknown.content) == (401, LOGIN_FAILED)
    assert (wrong.status_code, wrong.content) == (unknown.status_code, unknown.content)
    assert wrong.headers.raw == unknown.headers.raw
    assert unknown.headers["www-authenticate"] == "Bearer"
    assert "set-cookie" not in unknown.headers


def test_a_login_sets_a_strict_http_only_cookie_for_the_session_lifetime(browser: Server) -> None:
    response = log_in(browser.http)
    assert response.status_code == 204
    [header] = response.headers.get_list("set-cookie")
    name_value, *attributes = [part.strip() for part in header.split(";")]
    assert name_value == f"{SESSION_COOKIE}={session_of(response)}"
    assert sorted(a.lower() for a in attributes) == sorted(
        ["httponly", "max-age=86400", "path=/", "samesite=strict"]
    )
    remembered = log_in(browser.http, remember=True)
    assert "Max-Age=2592000" in remembered.headers["set-cookie"]


def test_the_cookie_is_secure_exactly_when_the_request_came_over_https(browser: Server) -> None:
    secure = TestClient(browser.app, base_url="https://127.0.0.1")
    try:
        response = log_in(secure)
    finally:
        secure.close()
    assert "secure" in [part.strip().lower() for part in response.headers["set-cookie"].split(";")]
    assert "secure" not in log_in(browser.http).headers["set-cookie"].lower()


def test_whoami_answers_with_a_session_cookie_and_401_without(browser: Server) -> None:
    secret = session_of(log_in(browser.http))
    assert browser.http.get(WHOAMI, headers=cookie(secret)).json() == {
        "user_id": 1,
        "username": OWNER,
        "kind": "session",
        "scope": "admin",
    }
    refused = browser.http.get(WHOAMI)
    assert refused.status_code == 401 and refused.headers["www-authenticate"] == "Bearer"


def test_every_login_gets_a_new_id_and_a_chosen_cookie_is_never_taken(browser: Server) -> None:
    chosen = "A" * 43
    assert browser.http.get(WHOAMI, headers=cookie(chosen)).status_code == 401
    first = session_of(log_in(browser.http, headers=cookie(chosen)))
    second = session_of(log_in(browser.http, headers=cookie(first)))
    assert len({chosen, first, second}) == 3
    assert browser.http.get(WHOAMI, headers=cookie(chosen)).status_code == 401
    for secret in (first, second):
        assert browser.http.get(WHOAMI, headers=cookie(secret)).status_code == 200


def test_a_token_in_the_cookie_and_a_session_as_bearer_are_both_refused(browser: Server) -> None:
    assert browser.token is not None
    secret = session_of(log_in(browser.http))
    assert browser.http.get(WHOAMI, headers=cookie(browser.token)).status_code == 401
    as_bearer = {"Authorization": f"Bearer {secret}"}
    assert browser.http.get(WHOAMI, headers=as_bearer).status_code == 401
    token = {"Authorization": f"Bearer {browser.token}"}
    assert browser.http.get(WHOAMI, headers=token).json()["kind"] == "token"


@pytest.mark.parametrize("authorization", ["Bearer nha_" + "x" * 43, "Basic b3duZXI6cHc=", "x"])
def test_a_bad_authorization_header_is_refused_even_beside_a_valid_cookie(
    browser: Server, authorization: str
) -> None:
    secret = session_of(log_in(browser.http))
    headers = {**cookie(secret), "Authorization": authorization}
    assert browser.http.get(WHOAMI, headers=headers).status_code == 401
    assert browser.http.get(WHOAMI, headers=cookie(secret)).status_code == 200


def test_logging_out_ends_the_session_and_clears_the_cookie(browser: Server) -> None:
    secret, other = session_of(log_in(browser.http)), session_of(log_in(browser.http))
    response = browser.http.delete(WHOAMI, headers=cookie(secret))
    assert response.status_code == 204
    assert 'boxspring_session=""' in response.headers["set-cookie"]
    assert "max-age=0" in response.headers["set-cookie"].lower()
    assert browser.http.get(WHOAMI, headers=cookie(secret)).status_code == 401
    assert browser.http.get(WHOAMI, headers=cookie(other)).status_code == 200


def test_sessions_are_listed_without_secrets_and_one_can_be_ended(browser: Server) -> None:
    secret, other = session_of(log_in(browser.http)), session_of(log_in(browser.http))
    listed = browser.http.get("/api/sessions", headers=cookie(secret))
    sessions = listed.json()["sessions"]
    assert [(s["id"], s["current"]) for s in sessions] == [(2, True), (3, False)]
    assert secret not in listed.text and other not in listed.text
    assert "token_hash" not in listed.text
    assert browser.http.delete("/api/sessions/3", headers=cookie(secret)).status_code == 204
    assert browser.http.get(WHOAMI, headers=cookie(other)).status_code == 401
    assert browser.http.delete("/api/sessions/3", headers=cookie(secret)).status_code == 404
    # The admin API token's row is no session: it cannot be ended this way.
    assert browser.http.delete("/api/sessions/1", headers=cookie(secret)).status_code == 404


def test_logging_out_everywhere_ends_every_session_but_no_token(browser: Server) -> None:
    secret, other = session_of(log_in(browser.http)), session_of(log_in(browser.http))
    assert browser.http.delete("/api/sessions", headers=cookie(secret)).status_code == 204
    for ended in (secret, other):
        assert browser.http.get(WHOAMI, headers=cookie(ended)).status_code == 401
    token = {"Authorization": f"Bearer {browser.token}"}
    assert browser.http.get(WHOAMI, headers=token).status_code == 200


@pytest.mark.parametrize(
    "tamper",
    [
        "UPDATE app_token SET scope = 'owner' WHERE kind = 'session'",
        "UPDATE app_user SET role = 'superadmin'",
        "UPDATE app_token SET expires_at = '2000-01-01T00:00:00+00:00' WHERE kind = 'session'",
        "DELETE FROM app_token WHERE kind = 'session'",
        "UPDATE app_token SET kind = 'token' WHERE kind = 'session'",
    ],
)
def test_a_session_row_changed_under_the_server_is_refused_on_the_next_request(
    browser: Server, tamper: str
) -> None:
    secret = session_of(log_in(browser.http))
    assert browser.http.get(WHOAMI, headers=cookie(secret)).status_code == 200
    browser.sql(tamper)
    assert browser.http.get(WHOAMI, headers=cookie(secret)).status_code == 401


def test_the_tenth_failure_from_an_address_gets_429_with_retry_after(browser: Server) -> None:
    for number in range(10):
        assert log_in(browser.http, username=f"guess-{number}").status_code == 401
    refused = log_in(browser.http)
    assert refused.status_code == 429
    assert refused.headers["retry-after"] == "60"
    browser.clock.now += 60
    assert log_in(browser.http).status_code == 204


def test_no_free_hashing_slot_is_a_503_and_a_freed_one_lets_the_login_in(
    browser: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(passwords, "SLOT_WAIT_SECONDS", 0.01)
    assert passwords._slots.acquire(timeout=1) and passwords._slots.acquire(timeout=1)
    try:
        busy = log_in(browser.http)
    finally:
        passwords._slots.release()
        passwords._slots.release()
    assert busy.status_code == 503 and "busy" in busy.json()["detail"]
    assert log_in(browser.http).status_code == 204


def test_a_password_changed_between_check_and_session_answers_401_with_no_session(
    browser: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = credentials.issue_session

    def changed_first(*args: Any, **options: Any) -> str | None:
        browser.sql("UPDATE app_user SET password_hash = 'changed meanwhile'")
        return real(*args, **options)

    monkeypatch.setattr(credentials, "issue_session", changed_first)
    response = log_in(browser.http)
    assert (response.status_code, response.content) == (401, LOGIN_FAILED)
    assert browser.sql("SELECT count(*) FROM app_token WHERE kind = 'session'") == [(0,)]


@pytest.mark.parametrize(
    "body",
    [
        {"username": OWNER},
        {"username": OWNER, "password": 1},
        {"username": OWNER, "password": OWNER_PASSWORD, "remember": "yes"},
        {"username": OWNER, "password": OWNER_PASSWORD, "extra": 1},
        {"username": OWNER, "password": "x" * 1025},
    ],
)
def test_a_malformed_login_is_a_422_without_echoing_it(browser: Server, body: Any) -> None:
    response = browser.http.post("/api/session", json=body)
    assert response.status_code == 422
    assert OWNER_PASSWORD not in response.text and "x" * 100 not in response.text


def insert_old_session(path: Path) -> None:
    """An ended session for user 1, written before the server starts."""
    engine = prepare_database(path)
    try:
        with write(engine) as connection:
            credentials.insert_session(connection, 1, remember=False, ip=None, user_agent=None)
    finally:
        engine.dispose()
    with closing(sqlite3.connect(path)) as raw, raw:
        raw.execute("UPDATE app_token SET last_used_at = '2000-01-01T00:00:00+00:00'")


def test_ended_sessions_are_pruned_when_the_server_starts(tmp_path: Path, clock: FakeClock) -> None:
    insert_old_session(tmp_path / "db" / "db.sqlite")
    with restored_logging(), serve(tmp_path, clock) as server:
        assert server.sql("SELECT kind FROM app_token") == [("token",)]


def test_with_two_factor_on_a_missing_or_wrong_code_is_401_and_only_a_missing_one_says_so(
    browser: Server, wall: None
) -> None:
    seed, _codes, _confirmed = enrol(browser, session_of(log_in(browser.http)))
    missing = log_in(browser.http)
    assert missing.status_code == 401
    assert missing.json() == {
        "detail": "this account needs its two-factor code",
        "code": "CODE_REQUIRED",
    }
    assert missing.headers["www-authenticate"] == "Bearer"
    wrong = log_in(browser.http, code="000000")
    assert (wrong.status_code, wrong.json()) == (401, {"detail": "wrong two-factor code"})
    assert SESSION_COOKIE not in wrong.headers.get("set-cookie", "")
    assert log_in(browser.http, code=code(1, seed)).status_code == 204


@pytest.mark.parametrize("typed", ["", "   "])
def test_with_two_factor_on_a_blank_code_is_the_same_401_as_a_missing_one(
    browser: Server, wall: None, typed: str
) -> None:
    seed, _codes, _confirmed = enrol(browser, session_of(log_in(browser.http)))
    blank = log_in(browser.http, code=typed)
    assert (blank.status_code, blank.json()) == (
        401,
        {"detail": "this account needs its two-factor code", "code": "CODE_REQUIRED"},
    )
    right = code(1, seed)
    assert log_in(browser.http, code=f" {right[:3]} {right[3:]} ").status_code == 204


def test_with_two_factor_on_a_wrong_password_still_gets_the_plain_login_failure(
    browser: Server, wall: None
) -> None:
    seed, _codes, _confirmed = enrol(browser, session_of(log_in(browser.http)))
    for typed in (None, code(1, seed)):
        wrong = log_in(browser.http, "not the password", code=typed)
        assert (wrong.status_code, wrong.content) == (401, LOGIN_FAILED)
    # The right code sent with a wrong password was not used up.
    assert log_in(browser.http, code=code(1, seed)).status_code == 204


@pytest.mark.parametrize(("length", "status"), [(64, 401), (65, 422)])
def test_a_sign_in_code_is_at_most_64_characters(
    browser: Server, wall: None, length: int, status: int
) -> None:
    enrol(browser, session_of(log_in(browser.http)))
    response = log_in(browser.http, code="A" * length)
    assert response.status_code == status
    assert "A" * length not in response.text


def test_a_recovery_code_with_a_look_alike_letter_is_refused_and_the_real_one_still_works(
    browser: Server, wall: None
) -> None:
    _seed, codes, _confirmed = enrol(browser, session_of(log_in(browser.http)))
    real = next(c for c in codes if "I" in c or "S" in c)
    swapped = (
        real.lower().replace("i", "\u0131", 1) if "I" in real else real.replace("S", "\u017f", 1)
    )
    assert log_in(browser.http, code=swapped).status_code == 401
    assert log_in(browser.http, code=real).status_code == 204


def test_the_session_cookie_is_named_boxspring_session_and_the_old_name_is_ignored(
    browser: Server,
) -> None:
    response = log_in(browser.http)
    assert response.headers["set-cookie"].startswith("boxspring_session=")
    secret = session_of(response)
    named = browser.http.get(WHOAMI, headers={"Cookie": f"boxspring_session={secret}"})
    assert named.status_code == 200
    old = browser.http.get(WHOAMI, headers={"Cookie": f"nha_session={secret}"})
    assert old.status_code == 401
