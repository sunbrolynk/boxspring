# Standard library
import logging
from pathlib import Path
from typing import Any

# Third party
import pytest
from sqlalchemy import Engine

# Internal
from app.db.adopt import prepare_database
from app.services.auth import accounts, credentials, passwords
from app.services.auth.accounts import Client
from app.services.auth.credentials import Caller, TokenRequest
from app.services.auth.errors import (
    AccountExistsError,
    CurrentPasswordError,
    ForbiddenError,
    LoginFailedError,
    NoAccountError,
    PasswordRuleError,
    RuleError,
    ThrottledError,
)
from app.services.auth.scopes import Scope
from app.services.auth.throttle import Throttle
from tests.conftest import FakeClock
from tests.services.auth.conftest import sql
from tests.support import OWNER, OWNER_PASSWORD, cheap_owner_hash

CLIENT = Client("192.0.2.7", "test-browser")
NEW_PASSWORD = "an entirely new passphrase 41b"
UNKNOWN = "nobody-by-this-name-8e1f"


def derive_calls(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    passwords.dummy_hash()  # cached after its first use, which hashes once itself
    calls: list[int] = []
    real = passwords._derive

    def spy(*args: Any) -> bytes:
        calls.append(1)
        return real(*args)

    monkeypatch.setattr(passwords, "_derive", spy)
    return calls


def caller_for(engine: Engine) -> Caller:
    secret = accounts.login(
        engine, Throttle(FakeClock()), OWNER, OWNER_PASSWORD, remember=True, client=CLIENT
    )
    found = credentials.resolve(engine, secret, "session")
    assert found is not None
    return found


@pytest.mark.parametrize("username", [OWNER, "OWNER", " owner", UNKNOWN, "bad\x00name"])
def test_every_failed_login_costs_exactly_one_scrypt(
    engine: Engine, monkeypatch: pytest.MonkeyPatch, clock: FakeClock, username: str
) -> None:
    calls = derive_calls(monkeypatch)
    with pytest.raises(LoginFailedError, match="wrong username or password"):
        accounts.login(
            engine,
            Throttle(clock),
            username,
            "not the password at all",
            remember=False,
            client=CLIENT,
        )
    assert calls == [1]


def test_a_right_login_costs_one_scrypt_and_matches_the_name_casefolded(
    engine: Engine, monkeypatch: pytest.MonkeyPatch, clock: FakeClock
) -> None:
    calls = derive_calls(monkeypatch)
    secret = accounts.login(
        engine, Throttle(clock), "OWNER", OWNER_PASSWORD, remember=False, client=CLIENT
    )
    assert calls == [1]
    assert credentials.resolve(engine, secret, "session") is not None


def test_a_throttled_login_is_refused_before_any_hashing(
    engine: Engine, monkeypatch: pytest.MonkeyPatch, clock: FakeClock
) -> None:
    throttle = Throttle(clock)
    for _ in range(5):
        throttle.failed("198.51.100.1", OWNER)
    calls = derive_calls(monkeypatch)
    with pytest.raises(ThrottledError):
        accounts.login(engine, throttle, OWNER, OWNER_PASSWORD, remember=False, client=CLIENT)
    assert calls == []
    clock.now += 1
    accounts.login(engine, throttle, OWNER, OWNER_PASSWORD, remember=False, client=CLIENT)
    assert calls == [1]


def test_failed_logins_log_the_reason_and_never_an_unknown_username(
    engine: Engine, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="app.auth")
    throttle = Throttle(clock)
    for username in (UNKNOWN, OWNER):
        with pytest.raises(LoginFailedError):
            accounts.login(
                engine, throttle, username, "wrong password here", remember=False, client=CLIENT
            )
    messages = [r.getMessage() for r in caplog.records if r.name == "app.auth"]
    assert messages == [
        "login failed reason=unknown_user user=unknown ip=192.0.2.7",
        "login failed reason=wrong_password user=owner ip=192.0.2.7",
    ]
    assert UNKNOWN not in caplog.text and "wrong password here" not in caplog.text


@pytest.mark.parametrize(
    "stored",
    [
        "scrypt$ln=21,r=8,p=3$AAECAwQFBgcICQoLDA0ODw$" + "A" * 43,
        "plaintext password",
        "",
    ],
)
def test_an_unreadable_stored_hash_refuses_the_login_with_a_warning_naming_the_user_id(
    engine: Engine, clock: FakeClock, caplog: pytest.LogCaptureFixture, stored: str
) -> None:
    caplog.set_level(logging.INFO, logger="app.auth")
    sql(engine, "UPDATE app_user SET password_hash = ?", stored)
    with pytest.raises(LoginFailedError):
        accounts.login(
            engine, Throttle(clock), OWNER, OWNER_PASSWORD, remember=False, client=CLIENT
        )
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert "stored password hash unreadable; login refused user_id=1" in [
        r.getMessage() for r in warnings
    ]
    assert sql(engine, "SELECT count(*) FROM app_token") == [(0,)]


def test_a_login_replaces_a_weaker_hash_with_a_current_one(
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="app.auth")
    weaker = passwords.hash_password(OWNER_PASSWORD)
    monkeypatch.setattr(passwords, "N_LOG2", 11)
    sql(engine, "UPDATE app_user SET password_hash = ?", weaker)
    accounts.login(engine, Throttle(clock), OWNER, OWNER_PASSWORD, remember=False, client=CLIENT)
    [(stored,)] = sql(engine, "SELECT password_hash FROM app_user")
    assert stored.startswith("scrypt$ln=11,") and weaker.startswith("scrypt$ln=10,")
    assert passwords.check_password(OWNER_PASSWORD, stored) is passwords.Check.MATCH
    assert "password rehashed with stronger parameters user_id=1" in caplog.text


def test_a_login_leaves_a_current_hash_alone(engine: Engine, clock: FakeClock) -> None:
    accounts.login(engine, Throttle(clock), OWNER, OWNER_PASSWORD, remember=False, client=CLIENT)
    assert sql(engine, "SELECT password_hash FROM app_user") == [(cheap_owner_hash(),)]


def test_a_password_change_between_check_and_session_fails_the_login_with_no_session(
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="app.auth")
    real = credentials.issue_session

    def changed_first(*args: Any, **options: Any) -> str | None:
        sql(engine, "UPDATE app_user SET password_hash = ?", passwords.hash_password(NEW_PASSWORD))
        return real(*args, **options)

    monkeypatch.setattr(credentials, "issue_session", changed_first)
    with pytest.raises(LoginFailedError):
        accounts.login(
            engine, Throttle(clock), OWNER, OWNER_PASSWORD, remember=False, client=CLIENT
        )
    assert sql(engine, "SELECT count(*) FROM app_token") == [(0,)]
    assert "login failed reason=password_changed user_id=1" in caplog.text


def test_changing_the_password_ends_every_session_and_returns_a_working_one(
    engine: Engine, clock: FakeClock
) -> None:
    other = accounts.login(
        engine, Throttle(clock), OWNER, OWNER_PASSWORD, remember=False, client=CLIENT
    )
    caller = caller_for(engine)
    token = credentials.create_token(engine, 1, TokenRequest("script", Scope.READ), via="test")[0]
    secret, remember = accounts.change_password(
        engine, Throttle(clock), caller, OWNER_PASSWORD, NEW_PASSWORD, CLIENT
    )
    assert remember is True
    assert credentials.resolve(engine, other, "session") is None
    assert credentials.resolve(engine, secret, "session") is not None
    assert credentials.resolve(engine, token, "token") is not None
    assert sql(engine, "SELECT count(*) FROM app_token WHERE kind = 'session'") == [(1,)]
    with pytest.raises(LoginFailedError):
        accounts.login(
            engine, Throttle(clock), OWNER, OWNER_PASSWORD, remember=False, client=CLIENT
        )


def test_a_password_change_racing_another_changes_nothing_and_raises(
    engine: Engine, monkeypatch: pytest.MonkeyPatch, clock: FakeClock
) -> None:
    caller = caller_for(engine)
    raced = passwords.hash_password("the other change won this 7c2")
    real = passwords.hash_password

    def other_change_lands_first(password: str) -> str:
        sql(engine, "UPDATE app_user SET password_hash = ?", raced)
        return real(password)

    monkeypatch.setattr(passwords, "hash_password", other_change_lands_first)
    with pytest.raises(CurrentPasswordError):
        accounts.change_password(
            engine, Throttle(clock), caller, OWNER_PASSWORD, NEW_PASSWORD, CLIENT
        )
    assert sql(engine, "SELECT password_hash FROM app_user") == [(raced,)]
    # Rolled back whole: the caller's own session was not ended either.
    assert sql(engine, "SELECT count(*) FROM app_token WHERE kind = 'session'") == [(1,)]


def test_a_wrong_current_password_is_refused_and_counts_toward_the_throttle(
    engine: Engine, clock: FakeClock
) -> None:
    caller = caller_for(engine)
    throttle = Throttle(clock)
    for _ in range(5):
        with pytest.raises(CurrentPasswordError):
            accounts.change_password(
                engine, throttle, caller, "not it at all", NEW_PASSWORD, CLIENT
            )
    with pytest.raises(ThrottledError):
        accounts.change_password(engine, throttle, caller, OWNER_PASSWORD, NEW_PASSWORD, CLIENT)
    assert sql(engine, "SELECT password_hash FROM app_user") == [(cheap_owner_hash(),)]


def test_a_new_password_breaking_a_rule_is_refused_and_nothing_changes(
    engine: Engine, clock: FakeClock
) -> None:
    caller = caller_for(engine)
    with pytest.raises(PasswordRuleError, match="too short"):
        accounts.change_password(engine, Throttle(clock), caller, OWNER_PASSWORD, "short", CLIENT)
    assert sql(engine, "SELECT password_hash FROM app_user") == [(cheap_owner_hash(),)]
    assert sql(engine, "SELECT count(*) FROM app_token WHERE kind = 'session'") == [(1,)]


@pytest.mark.parametrize(("revoke_tokens", "revoked"), [(False, 0), (True, 1)])
def test_a_reset_ends_every_session_and_revokes_tokens_only_when_asked(
    engine: Engine, clock: FakeClock, revoke_tokens: bool, revoked: int
) -> None:
    session = accounts.login(
        engine, Throttle(clock), OWNER, OWNER_PASSWORD, remember=False, client=CLIENT
    )
    token = credentials.create_token(engine, 1, TokenRequest("script", Scope.READ), via="test")[0]
    assert accounts.reset_password(engine, NEW_PASSWORD, revoke_tokens=revoke_tokens) == (
        1,
        revoked,
    )
    assert credentials.resolve(engine, session, "session") is None
    assert (credentials.resolve(engine, token, "token") is None) is revoke_tokens
    accounts.login(engine, Throttle(clock), OWNER, NEW_PASSWORD, remember=False, client=CLIENT)


def test_a_reset_without_an_account_says_to_create_one(tmp_path: Path, cheap_scrypt: None) -> None:
    empty = prepare_database(tmp_path / "empty.sqlite")
    try:
        with pytest.raises(NoAccountError, match="user create"):
            accounts.reset_password(empty, NEW_PASSWORD, revoke_tokens=False)
    finally:
        empty.dispose()


def test_an_admin_token_needs_the_current_password_and_a_narrower_one_does_not(
    engine: Engine, clock: FakeClock
) -> None:
    caller = caller_for(engine)
    throttle = Throttle(clock)
    admin = TokenRequest("admin script", Scope.ADMIN)
    with pytest.raises(ForbiddenError, match="needs current_password"):
        accounts.create_api_token(engine, throttle, caller, admin, None, CLIENT)
    with pytest.raises(CurrentPasswordError):
        accounts.create_api_token(engine, throttle, caller, admin, "wrong one", CLIENT)
    assert sql(engine, "SELECT count(*) FROM app_token WHERE kind = 'token'") == [(0,)]
    accounts.create_api_token(engine, throttle, caller, admin, OWNER_PASSWORD, CLIENT)
    run = TokenRequest("run script", Scope.RUN)
    accounts.create_api_token(engine, throttle, caller, run, None, CLIENT)
    assert sql(engine, "SELECT scope FROM app_token WHERE kind = 'token'") == [("admin",), ("run",)]


def test_there_is_only_ever_one_account(engine: Engine) -> None:
    with pytest.raises(AccountExistsError):
        accounts.insert_first_account(engine, "second", cheap_owner_hash(), via="test")
    assert sql(engine, "SELECT username FROM app_user") == [(OWNER,)]


@pytest.mark.parametrize(("a", "b"), [("Owner", "OWNER"), ("Straße", "STRASSE"), ("é", "É")])
def test_usernames_match_casefolded_in_nfc(a: str, b: str) -> None:
    assert accounts.username_key(a) == accounts.username_key(b)
    assert accounts.username_key(a) != accounts.username_key(a + "x")


@pytest.mark.parametrize(
    ("username", "rule"),
    [
        ("", "1 to 64"),
        ("x" * 65, "1 to 64"),
        (" owner", "space"),
        ("owner ", "space"),
        ("own\x00er", "control"),
    ],
)
def test_a_username_breaking_a_rule_is_refused(username: str, rule: str) -> None:
    with pytest.raises(RuleError, match=rule):
        accounts.checked_username(username)


@pytest.mark.parametrize("username", ["o", "x" * 64, "Ünïcode name", "first.last-2"])
def test_a_username_inside_the_rules_is_kept_as_typed_in_nfc(username: str) -> None:
    assert accounts.checked_username(username) == username
