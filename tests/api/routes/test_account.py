# Standard library
import logging
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

# Third party
import httpx
import pytest

# Internal
from app.services.auth import accounts, credentials, second_factor
from app.services.auth.passwords import Check, check_password
from tests.conftest import SENTINEL_SEED, code
from tests.support import OWNER_PASSWORD, Server, cookie, log_in, session_of

NEW_PASSWORD = "a brand new passphrase for this 9d"
WHOAMI = "/api/session"


def change(server: Server, secret: str, current: str, new: str = NEW_PASSWORD) -> httpx.Response:
    body = {"current_password": current, "new_password": new}
    response: httpx.Response = server.http.put(
        "/api/account/password", headers=cookie(secret), json=body
    )
    return response


def test_a_password_change_ends_every_session_and_hands_back_one_that_works(
    browser: Server,
) -> None:
    secret, other = session_of(log_in(browser.http)), session_of(log_in(browser.http))
    response = change(browser, secret, OWNER_PASSWORD)
    assert response.status_code == 204
    fresh = session_of(response)
    assert fresh not in (secret, other)
    for ended in (secret, other):
        assert browser.http.get(WHOAMI, headers=cookie(ended)).status_code == 401
    assert browser.http.get(WHOAMI, headers=cookie(fresh)).status_code == 200
    token = {"Authorization": f"Bearer {browser.token}"}
    assert browser.http.get(WHOAMI, headers=token).status_code == 200
    assert log_in(browser.http).status_code == 401
    assert log_in(browser.http, NEW_PASSWORD).status_code == 204


def test_the_returned_cookie_keeps_the_remember_me_choice(browser: Server) -> None:
    secret = session_of(log_in(browser.http, remember=True))
    response = change(browser, secret, OWNER_PASSWORD)
    assert "Max-Age=2592000" in response.headers["set-cookie"]


@pytest.mark.parametrize(
    ("current", "new", "status"),
    [
        ("not my password", NEW_PASSWORD, 403),
        (OWNER_PASSWORD, "tiny pw", 422),
        (OWNER_PASSWORD, "owner owner owner", 422),
    ],
)
def test_a_refused_change_leaves_the_password_and_sessions_alone(
    browser: Server, current: str, new: str, status: int
) -> None:
    secret = session_of(log_in(browser.http))
    response = change(browser, secret, current, new)
    assert response.status_code == status
    assert new not in response.text and current not in response.text
    assert browser.http.get(WHOAMI, headers=cookie(secret)).status_code == 200
    assert log_in(browser.http).status_code == 204


def test_an_api_token_cannot_change_the_password(browser: Server) -> None:
    body = {"current_password": OWNER_PASSWORD, "new_password": NEW_PASSWORD}
    token = {"Authorization": f"Bearer {browser.token}"}
    response = browser.http.put("/api/account/password", headers=token, json=body)
    assert response.status_code == 403
    assert log_in(browser.http).status_code == 204


TOTP = "/api/account/totp"
WRONG_CODE = "000000"
CODE_REQUIRED = {"detail": "this account needs its two-factor code", "code": "CODE_REQUIRED"}


def post(server: Server, path: str, secret: str, **body: object) -> httpx.Response:
    response: httpx.Response = server.http.post(path, headers=cookie(secret), json=body)
    return response


def enrol(server: Server, secret: str) -> tuple[str, list[str], httpx.Response]:
    """Two-factor turned on through the API with the step at AT; its seed, the recovery codes
    and the confirming answer, whose cookie is the one live session.
    """
    started = post(server, TOTP, secret)
    assert started.status_code == 200
    seed = started.json()["secret"]
    confirmed = post(
        server, TOTP + "/confirm", secret, current_password=OWNER_PASSWORD, code=code(0, seed)
    )
    assert confirmed.status_code == 200
    return seed, confirmed.json()["recovery_codes"], confirmed


def state(server: Server, secret: str) -> object:
    return server.http.get(TOTP, headers=cookie(secret)).json()


def test_turning_two_factor_on_ends_other_sessions_and_sign_in_then_needs_a_code(
    browser: Server, wall: None
) -> None:
    secret = session_of(log_in(browser.http, remember=True))
    other = session_of(log_in(browser.http))
    assert state(browser, secret) == {
        "enabled": False,
        "pending": False,
        "locked": False,
        "recovery_codes_left": 0,
    }
    seed, codes, confirmed = enrol(browser, secret)
    fresh = session_of(confirmed)
    assert "Max-Age=2592000" in confirmed.headers["set-cookie"]
    for ended in (secret, other):
        assert browser.http.get(WHOAMI, headers=cookie(ended)).status_code == 401
    assert state(browser, fresh) == {
        "enabled": True,
        "pending": False,
        "locked": False,
        "recovery_codes_left": 10,
    }
    assert len(set(codes)) == 10
    assert log_in(browser.http).status_code == 401
    assert log_in(browser.http, code=code(0, seed)).status_code == 401
    assert log_in(browser.http, code=code(1, seed)).status_code == 204


@pytest.mark.parametrize("path", [TOTP + "/disable", "/api/account/recovery-codes"])
def test_turning_off_or_replacing_codes_ends_other_sessions_and_keeps_remember_me(
    browser: Server, wall: None, path: str
) -> None:
    seed, codes, confirmed = enrol(browser, session_of(log_in(browser.http, remember=True)))
    mine = session_of(confirmed)
    other = session_of(log_in(browser.http, code=code(1, seed)))
    response = post(browser, path, mine, current_password=OWNER_PASSWORD, code=codes[0])
    assert response.status_code == (204 if path == TOTP + "/disable" else 200)
    fresh = session_of(response)
    assert "Max-Age=2592000" in response.headers["set-cookie"]
    for ended in (mine, other):
        assert browser.http.get(WHOAMI, headers=cookie(ended)).status_code == 401
    assert browser.http.get(WHOAMI, headers=cookie(fresh)).status_code == 200


@pytest.mark.parametrize("path", [TOTP, TOTP + "/confirm", "/api/account/recovery-codes"])
def test_answers_carrying_a_secret_or_codes_are_never_cached(
    browser: Server, wall: None, path: str
) -> None:
    secret = session_of(log_in(browser.http))
    if path == TOTP:
        response = post(browser, TOTP, secret)
    else:
        seed, _codes, confirmed = enrol(browser, secret)
        response = confirmed
        if path != TOTP + "/confirm":
            response = post(
                browser,
                path,
                session_of(confirmed),
                current_password=OWNER_PASSWORD,
                code=code(1, seed),
            )
    assert response.status_code == 200
    assert response.headers.get_list("cache-control") == ["no-store"]


def database_bytes(server: Server) -> bytes:
    path = Path(server.settings.database_path)
    return b"".join(
        p.read_bytes() for p in (path, path.with_name(path.name + "-wal")) if p.exists()
    )


def test_the_secret_and_recovery_codes_are_never_logged_echoed_or_stored_in_clear(
    browser: Server, wall: None, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    secret = session_of(log_in(browser.http))
    started = post(browser, TOTP, secret)
    seed, uri = started.json()["secret"], started.json()["otpauth_uri"]
    refused = post(browser, TOTP + "/confirm", secret, current_password=OWNER_PASSWORD, code="1")
    assert refused.status_code == 403
    confirmed = post(
        browser, TOTP + "/confirm", secret, current_password=OWNER_PASSWORD, code=code(0, seed)
    )
    codes = confirmed.json()["recovery_codes"]
    assert log_in(browser.http, code=code(1, seed)).status_code == 204
    wrong = log_in(browser.http, code=codes[0].lower()[:-1] + "9")
    assert wrong.status_code == 401
    assert log_in(browser.http, code=codes[0]).status_code == 204
    replaced = post(
        browser,
        "/api/account/recovery-codes",
        session_of(confirmed),
        current_password=OWNER_PASSWORD,
        code=codes[1],
    )
    new_codes = replaced.json()["recovery_codes"]
    stored = database_bytes(browser)
    assert all(code.encode() not in stored for code in codes + new_codes)
    assert all(credentials.digest(code).encode() in stored for code in new_codes)
    off = post(
        browser,
        TOTP + "/disable",
        session_of(replaced),
        current_password=OWNER_PASSWORD,
        code=new_codes[0],
    )
    assert off.status_code == 204
    hidden = [seed, uri, *codes, *new_codes, code(0, seed), code(1, seed)]
    # Whole numbers only: a random six-digit code could sit inside some longer number.
    assert not any(re.search(rf"(?<![0-9]){re.escape(s)}(?![0-9])", caplog.text) for s in hidden)
    for response in (started, refused, confirmed, wrong, replaced, off):
        assert not any(s in str(response.request.url) for s in hidden)
    for response in (refused, wrong, off):
        assert not any(s in response.text for s in hidden)


def test_two_factor_changes_in_the_wrong_state_are_409_and_change_nothing(
    browser: Server, wall: None
) -> None:
    secret = session_of(log_in(browser.http))
    body = {"current_password": OWNER_PASSWORD, "code": code()}
    for path in (TOTP + "/confirm", TOTP + "/disable", "/api/account/recovery-codes"):
        assert post(browser, path, secret, **body).status_code == 409
    seed, codes, confirmed = enrol(browser, secret)
    fresh = session_of(confirmed)
    assert post(browser, TOTP, fresh).status_code == 409
    again = post(browser, TOTP + "/confirm", fresh, current_password=OWNER_PASSWORD, code=codes[0])
    assert again.status_code == 409
    assert seed not in again.text
    assert browser.sql("SELECT totp_secret, totp_pending_secret FROM app_user") == [(seed, None)]
    assert browser.sql("SELECT count(*) FROM app_recovery_code") == [(10,)]


def test_with_two_factor_on_a_password_change_needs_a_code_and_says_so(
    browser: Server, wall: None
) -> None:
    seed, _codes, confirmed = enrol(browser, session_of(log_in(browser.http)))
    secret = session_of(confirmed)
    missing = change(browser, secret, OWNER_PASSWORD)
    assert (missing.status_code, missing.json()) == (
        403,
        CODE_REQUIRED,
    )
    body = {"current_password": OWNER_PASSWORD, "new_password": NEW_PASSWORD, "code": WRONG_CODE}
    wrong = browser.http.put("/api/account/password", headers=cookie(secret), json=body)
    assert (wrong.status_code, wrong.json()) == (403, {"detail": second_factor.WRONG})
    body["code"] = code(1, seed)
    assert (
        browser.http.put("/api/account/password", headers=cookie(secret), json=body).status_code
        == 204
    )


@pytest.mark.parametrize(("length", "status"), [(64, 403), (65, 422)])
@pytest.mark.parametrize("route", ["password", "disable"])
def test_a_change_code_is_at_most_64_characters(
    browser: Server, wall: None, route: str, length: int, status: int
) -> None:
    _seed, _codes, confirmed = enrol(browser, session_of(log_in(browser.http)))
    body: dict[str, object] = {"current_password": OWNER_PASSWORD, "code": "A" * length}
    if route == "password":
        body["new_password"] = NEW_PASSWORD
        response = browser.http.put(
            "/api/account/password", headers=cookie(session_of(confirmed)), json=body
        )
    else:
        response = post(browser, TOTP + "/disable", session_of(confirmed), **body)
    assert response.status_code == status
    assert "A" * length not in response.text


ACCOUNT_CHANGED = {"detail": "your account changed while this was being checked; try again"}


def changed_meanwhile_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and "changed_meanwhile" in r.getMessage()
    ]


def race_after_reauthenticate(
    server: Server, monkeypatch: pytest.MonkeyPatch, column: str, value: str
) -> None:
    """Change column through a separate connection once the re-authentication has passed."""
    real = accounts.reauthenticate

    def changed_meanwhile(*args: Any, **options: Any) -> Any:
        factor = real(*args, **options)
        with closing(sqlite3.connect(server.settings.database_path)) as other, other:
            other.execute(f"UPDATE app_user SET {column} = ?", (value,))
        return factor

    monkeypatch.setattr(accounts, "reauthenticate", changed_meanwhile)


@pytest.mark.parametrize(
    ("column", "value"), [("totp_secret", SENTINEL_SEED), ("password_hash", "raced")]
)
def test_a_password_change_racing_an_account_change_is_403_and_changes_nothing(
    browser: Server,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    column: str,
    value: str,
) -> None:
    secret = session_of(log_in(browser.http))
    race_after_reauthenticate(browser, monkeypatch, column, value)
    response = change(browser, secret, OWNER_PASSWORD)
    assert (response.status_code, response.json()) == (403, ACCOUNT_CHANGED)
    assert "set-cookie" not in response.headers
    [(stored,)] = browser.sql("SELECT password_hash FROM app_user")
    assert check_password(NEW_PASSWORD, stored) is not Check.MATCH
    assert browser.http.get(WHOAMI, headers=cookie(secret)).status_code == 200
    assert changed_meanwhile_lines(caplog) == [
        "change refused reason=changed_meanwhile action=change_password user_id=1"
    ]
    assert SENTINEL_SEED not in caplog.text and NEW_PASSWORD not in caplog.text


def test_a_wrong_current_password_is_still_a_wrong_password_and_no_race(
    browser: Server, caplog: pytest.LogCaptureFixture
) -> None:
    secret = session_of(log_in(browser.http))
    response = change(browser, secret, "not my password at all")
    assert (response.status_code, response.json()) == (
        403,
        {"detail": "the current password is wrong"},
    )
    assert changed_meanwhile_lines(caplog) == []


@pytest.mark.parametrize("typed", ["", "   "])
def test_a_blank_code_confirming_a_change_or_the_setup_is_403_code_required(
    browser: Server, wall: None, typed: str
) -> None:
    secret = session_of(log_in(browser.http))
    seed = post(browser, TOTP, secret).json()["secret"]
    confirm = post(browser, TOTP + "/confirm", secret, current_password=OWNER_PASSWORD, code=typed)
    assert (confirm.status_code, confirm.json()) == (403, CODE_REQUIRED)
    assert browser.sql("SELECT totp_secret, totp_pending_secret FROM app_user") == [(None, seed)]
    _seed, _codes, confirmed = enrol(browser, secret)
    body = {"current_password": OWNER_PASSWORD, "new_password": NEW_PASSWORD, "code": typed}
    headers = cookie(session_of(confirmed))
    changed = browser.http.put("/api/account/password", headers=headers, json=body)
    assert (changed.status_code, changed.json()) == (403, CODE_REQUIRED)


def end_sessions_once_checked(server: Server, monkeypatch: pytest.MonkeyPatch) -> None:
    """Sign out everywhere through a separate connection once the current password passed."""
    real = accounts._checked_password

    def signed_out_meanwhile(*args: Any, **options: Any) -> Any:
        factor = real(*args, **options)
        server.sql("DELETE FROM app_token WHERE kind = 'session'")
        return factor

    monkeypatch.setattr(accounts, "_checked_password", signed_out_meanwhile)


SESSION_ENDED_STATE = (
    "SELECT password_hash, totp_secret, totp_pending_secret, totp_last_step, totp_failures "
    "FROM app_user"
)


def session_ended_state(server: Server) -> list[list[tuple[Any, ...]]]:
    return [
        server.sql(SESSION_ENDED_STATE),
        server.sql("SELECT code_hash FROM app_recovery_code ORDER BY id"),
        server.sql("SELECT id FROM app_token WHERE kind = 'token' ORDER BY id"),
    ]


@pytest.mark.parametrize(
    "path",
    [
        "/api/account/password",
        TOTP + "/confirm",
        TOTP + "/disable",
        "/api/account/recovery-codes",
        "/api/tokens",
    ],
)
def test_a_change_whose_session_ended_meanwhile_is_401_and_changes_nothing(
    browser: Server, wall: None, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    secret = session_of(log_in(browser.http))
    typed = code(0, post(browser, TOTP, secret).json()["secret"])
    two_factor = path not in (TOTP + "/confirm", "/api/account/password")
    if two_factor:
        seed, _codes, confirmed = enrol(browser, secret)
        secret, typed = session_of(confirmed), code(1, seed)
    body = {"current_password": OWNER_PASSWORD, "code": typed}
    if path == "/api/account/password":
        body["new_password"] = NEW_PASSWORD
    if path == "/api/tokens":
        body.update(name="admin script", scope="admin")
    before = session_ended_state(browser)
    end_sessions_once_checked(browser, monkeypatch)
    method = "PUT" if path == "/api/account/password" else "POST"
    response = browser.http.request(method, path, headers=cookie(secret), json=body)
    assert (response.status_code, response.json()) == (
        401,
        {"detail": "your session ended; sign in again"},
    )
    assert "set-cookie" not in response.headers
    assert session_ended_state(browser) == before
    assert browser.sql("SELECT count(*) FROM app_token WHERE kind = 'session'") == [(0,)]
    if two_factor:
        # The code was not used up, so it still signs in.
        assert log_in(browser.http, code=typed).status_code == 204
