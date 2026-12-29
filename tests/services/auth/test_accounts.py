# Standard library
import logging
from pathlib import Path
from typing import Any

# Third party
import pytest
from sqlalchemy import Engine

# Internal
from app.db.adopt import prepare_database
from app.services.auth import accounts, credentials, passwords, second_factor, totp
from app.services.auth.accounts import Client
from app.services.auth.credentials import Caller, TokenRequest
from app.services.auth.errors import (
    AccountChangedError,
    AccountExistsError,
    ChangeCodeError,
    CodeRefusedError,
    CodeRequiredError,
    CurrentPasswordError,
    ForbiddenError,
    LoginFailedError,
    NoAccountError,
    PasswordRuleError,
    RuleError,
    ThrottledError,
    TwoFactorStateError,
)
from app.services.auth.scopes import Scope
from app.services.auth.throttle import Throttle
from tests.conftest import AT, SENTINEL_SEED, FakeClock, code
from tests.services.auth.conftest import spend_sign_in_budget, sql, turn_on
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


def test_an_unreadable_stored_hash_is_logged_even_when_the_sign_in_budget_is_spent(
    engine: Engine, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    sql(engine, "UPDATE app_user SET password_hash = 'plaintext password'")
    spend_sign_in_budget(10)
    caplog.clear()
    with pytest.raises(LoginFailedError):
        accounts.login(
            engine, Throttle(clock), OWNER, OWNER_PASSWORD, remember=False, client=CLIENT
        )
    assert [r.getMessage() for r in caplog.records] == [
        "stored password hash unreadable; login refused user_id=1"
    ]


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
    assert "login failed reason=credentials_changed user_id=1" in caplog.text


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
    with pytest.raises(AccountChangedError):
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


def test_a_refused_password_confirmation_spends_the_sign_in_budget(
    engine: Engine, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    caller = caller_for(engine)
    throttle = Throttle(clock)
    refused = "password confirmation refused user_id=1 ip=192.0.2.7"
    for spent in (0, 9):
        spend_sign_in_budget(spent)
        caplog.clear()
        with pytest.raises(CurrentPasswordError):
            accounts.change_password(
                engine, throttle, caller, "not it at all", NEW_PASSWORD, CLIENT
            )
        logged = [r.getMessage() for r in caplog.records]
        assert logged == ([refused] if spent == 0 else [])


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


WRONG_CODE = "000000"
TWO_FACTOR_COLUMNS = "SELECT totp_secret, totp_pending_secret, totp_last_step, totp_failures"


def sign_in(engine: Engine, throttle: Throttle, typed: str | None = None) -> str:
    return accounts.login(
        engine, throttle, OWNER, OWNER_PASSWORD, typed, remember=False, client=CLIENT
    )


def signed_in(engine: Engine, clock: FakeClock) -> tuple[str, Caller]:
    """A remembered session made while two-factor is still off, and its caller."""
    secret = accounts.login(
        engine, Throttle(clock), OWNER, OWNER_PASSWORD, remember=True, client=CLIENT
    )
    found = credentials.resolve(engine, secret, "session")
    assert found is not None
    return secret, found


def sessions(engine: Engine) -> int:
    count: int = sql(engine, "SELECT count(*) FROM app_token WHERE kind = 'session'")[0][0]
    return count


def failures(engine: Engine) -> int:
    count: int = sql(engine, "SELECT totp_failures FROM app_user")[0][0]
    return count


def lock_lines(caplog: pytest.LogCaptureFixture) -> int:
    return sum("authenticator codes locked after" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_a_code_from_one_step_either_side_signs_in(
    engine: Engine, wall: None, clock: FakeClock, offset: int
) -> None:
    turn_on(engine)
    secret = sign_in(engine, Throttle(clock), code(offset))
    assert credentials.resolve(engine, secret, "session") is not None


@pytest.mark.parametrize("offset", [-2, 2])
def test_a_code_two_steps_away_is_refused_with_no_session(
    engine: Engine, wall: None, clock: FakeClock, offset: int
) -> None:
    turn_on(engine)
    with pytest.raises(CodeRefusedError, match="wrong two-factor code"):
        sign_in(engine, Throttle(clock), code(offset))
    assert sessions(engine) == 0


def test_a_code_signs_in_once_and_an_older_one_never_after_a_newer_one(
    engine: Engine, wall: None, clock: FakeClock
) -> None:
    turn_on(engine)
    throttle = Throttle(clock)
    sign_in(engine, throttle, code(0))
    with pytest.raises(CodeRefusedError, match="already used"):
        sign_in(engine, throttle, code(0))
    sign_in(engine, throttle, code(1))
    with pytest.raises(CodeRefusedError, match="already used"):
        sign_in(engine, throttle, code(-1))
    assert sessions(engine) == 2


def test_with_two_factor_off_no_code_is_asked_and_a_sent_one_is_ignored(
    engine: Engine, clock: FakeClock
) -> None:
    sign_in(engine, Throttle(clock))
    sign_in(engine, Throttle(clock), WRONG_CODE)
    assert sessions(engine) == 2


def test_right_password_and_wrong_code_never_clear_the_streak_and_five_are_throttled(
    engine: Engine, wall: None, clock: FakeClock
) -> None:
    turn_on(engine)
    throttle = Throttle(clock)
    for _ in range(5):
        with pytest.raises(CodeRefusedError):
            sign_in(engine, throttle, WRONG_CODE)
    with pytest.raises(ThrottledError):
        sign_in(engine, throttle, code())
    clock.now += 1
    sign_in(engine, throttle, code())


@pytest.mark.parametrize("two_factor", [False, True])
def test_the_throttle_is_cleared_only_once_the_session_exists(
    engine: Engine, wall: None, clock: FakeClock, two_factor: bool
) -> None:
    seen: list[int] = []

    class Watched(Throttle):
        def succeeded(self, ip: str, username: str | None = None) -> None:
            seen.append(sessions(engine))
            super().succeeded(ip, username)

    if two_factor:
        turn_on(engine)
    sign_in(engine, Watched(clock), code() if two_factor else None)
    assert seen == [1]


def test_a_wrong_code_confirming_a_change_never_clears_the_streak(
    engine: Engine, wall: None, clock: FakeClock
) -> None:
    _secret, caller = signed_in(engine, clock)
    turn_on(engine)
    throttle = Throttle(clock)
    for _ in range(5):
        with pytest.raises(ChangeCodeError):
            accounts.change_password(
                engine, throttle, caller, OWNER_PASSWORD, NEW_PASSWORD, CLIENT, WRONG_CODE
            )
    with pytest.raises(ThrottledError):
        accounts.change_password(
            engine, throttle, caller, OWNER_PASSWORD, NEW_PASSWORD, CLIENT, code()
        )
    assert sql(engine, "SELECT password_hash FROM app_user") == [(cheap_owner_hash(),)]


def test_the_hundredth_wrong_code_locks_authenticator_codes_but_not_recovery_codes(
    engine: Engine, wall: None, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="app.auth")
    codes = turn_on(engine)
    sql(engine, "UPDATE app_user SET totp_failures = 99")
    with pytest.raises(CodeRefusedError, match="wrong two-factor code"):
        sign_in(engine, Throttle(clock), WRONG_CODE)
    assert (failures(engine), lock_lines(caplog)) == (100, 1)
    with pytest.raises(CodeRefusedError, match="locked after 100"):
        sign_in(engine, Throttle(clock), code())
    assert (failures(engine), lock_lines(caplog)) == (101, 1)
    assert sessions(engine) == 0
    sign_in(engine, Throttle(clock), codes[0])
    assert sessions(engine) == 1
    assert failures(engine) >= 100


def test_a_recovery_code_signs_in_once_typed_in_any_case_or_grouping(
    engine: Engine, wall: None, clock: FakeClock
) -> None:
    codes = turn_on(engine)
    throttle = Throttle(clock)
    typed = " ".join(codes[0][i : i + 4] for i in range(0, 26, 4)).lower()
    sign_in(engine, throttle, typed)
    with pytest.raises(CodeRefusedError, match="wrong two-factor code"):
        sign_in(engine, throttle, codes[0])
    sign_in(engine, throttle, "-".join(codes[1][i : i + 5] for i in range(0, 26, 5)))
    assert second_factor.recovery_codes_left(engine, 1) == 8
    assert sessions(engine) == 2


def test_a_missing_code_counts_as_a_wrong_one_until_a_right_one_clears_it(
    engine: Engine, wall: None, clock: FakeClock
) -> None:
    turn_on(engine)
    throttle = Throttle(clock)
    with pytest.raises(CodeRequiredError):
        sign_in(engine, throttle)
    assert failures(engine) == 1
    for _ in range(4):
        with pytest.raises(CodeRequiredError):
            sign_in(engine, throttle)
    with pytest.raises(ThrottledError):
        sign_in(engine, throttle, code())
    clock.now += 1
    sign_in(engine, throttle, code())
    assert failures(engine) == 0


def test_two_factor_turned_on_between_check_and_session_leaves_no_session(
    engine: Engine, monkeypatch: pytest.MonkeyPatch, clock: FakeClock
) -> None:
    real = credentials.issue_session

    def turned_on_first(*args: Any, **options: Any) -> str | None:
        sql(engine, "UPDATE app_user SET totp_secret = ?", SENTINEL_SEED)
        return real(*args, **options)

    monkeypatch.setattr(credentials, "issue_session", turned_on_first)
    with pytest.raises(LoginFailedError):
        sign_in(engine, Throttle(clock))
    assert sessions(engine) == 0


@pytest.mark.parametrize("change", ["confirm", "disable", "regenerate"])
def test_each_two_factor_change_ends_every_other_session_and_keeps_remember_me(
    engine: Engine, wall: None, clock: FakeClock, change: str
) -> None:
    other = sign_in(engine, Throttle(clock))
    old, caller = signed_in(engine, clock)
    throttle = Throttle(clock)
    if change == "confirm":
        sql(engine, "UPDATE app_user SET totp_pending_secret = ?", SENTINEL_SEED)
        codes, secret, remember = accounts.confirm_two_factor(
            engine, throttle, caller, OWNER_PASSWORD, code(), CLIENT
        )
        assert len(codes) == 10
    else:
        turn_on(engine)
        if change == "disable":
            secret, remember = accounts.disable_two_factor(
                engine, throttle, caller, OWNER_PASSWORD, code(), CLIENT
            )
        else:
            _codes, secret, remember = accounts.replace_recovery_codes(
                engine, throttle, caller, OWNER_PASSWORD, code(), CLIENT
            )
    assert remember is True
    for ended in (other, old):
        assert credentials.resolve(engine, ended, "session") is None
    assert credentials.resolve(engine, secret, "session") is not None
    assert sql(engine, "SELECT remember FROM app_token WHERE kind = 'session'") == [(1,)]


def test_confirming_turns_two_factor_on_with_its_step_used_and_new_recovery_codes(
    engine: Engine, wall: None, clock: FakeClock
) -> None:
    _old, caller = signed_in(engine, clock)
    secret, _uri = accounts.start_two_factor(engine, caller)
    sql(engine, "UPDATE app_user SET totp_pending_secret = ?", SENTINEL_SEED)
    with pytest.raises(ChangeCodeError, match="wrong two-factor code"):
        accounts.confirm_two_factor(engine, Throttle(clock), caller, OWNER_PASSWORD, "1", CLIENT)
    codes, _new, _remember = accounts.confirm_two_factor(
        engine, Throttle(clock), caller, OWNER_PASSWORD, code(), CLIENT
    )
    row = sql(engine, TWO_FACTOR_COLUMNS + " FROM app_user")
    assert row == [(SENTINEL_SEED, None, totp.step_at(AT), 0)]
    assert secret != SENTINEL_SEED
    with pytest.raises(CodeRefusedError, match="already used"):
        sign_in(engine, Throttle(clock), code())
    sign_in(engine, Throttle(clock), codes[0])


def test_an_unreadable_stored_secret_refuses_codes_uncounted_and_a_recovery_code_works(
    engine: Engine, wall: None, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="app.auth")
    codes = turn_on(engine)
    sql(engine, "UPDATE app_user SET totp_secret = 'not base32 at all'")
    with pytest.raises(CodeRefusedError, match="cannot be read"):
        sign_in(engine, Throttle(clock), code())
    assert failures(engine) == 0
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert "stored two-factor secret unreadable; code refused user_id=1" in warnings
    sign_in(engine, Throttle(clock), codes[0])
    assert sessions(engine) == 1


@pytest.mark.parametrize("disable", [False, True])
def test_a_reset_turns_two_factor_off_only_when_asked(
    engine: Engine, caplog: pytest.LogCaptureFixture, disable: bool
) -> None:
    caplog.set_level(logging.INFO, logger="app.auth")
    codes = turn_on(engine)
    sql(
        engine,
        "UPDATE app_user SET totp_pending_secret = 'P', totp_last_step = 5, totp_failures = 7",
    )
    accounts.reset_password(engine, NEW_PASSWORD, revoke_tokens=False, disable_totp=disable)
    row = sql(engine, TWO_FACTOR_COLUMNS + " FROM app_user")
    left = second_factor.recovery_codes_left(engine, 1)
    warned = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and "two-factor turned off" in r.getMessage()
    ]
    if disable:
        assert (row, left) == ([(None, None, None, 0)], 0)
        assert warned == ["two-factor turned off user_id=1 via=cli"]
    else:
        assert (row, left) == ([(SENTINEL_SEED, "P", 5, 7)], 10)
        assert warned == []
    assert SENTINEL_SEED not in caplog.text
    assert not any(c in caplog.text for c in codes)


def test_confirming_without_a_waiting_secret_is_a_state_error(
    engine: Engine, wall: None, clock: FakeClock
) -> None:
    _old, caller = signed_in(engine, clock)
    with pytest.raises(TwoFactorStateError, match="first"):
        accounts.confirm_two_factor(engine, Throttle(clock), caller, OWNER_PASSWORD, code(), CLIENT)
    assert sql(engine, TWO_FACTOR_COLUMNS + " FROM app_user") == [(None, None, None, 0)]


@pytest.mark.parametrize("change", [accounts.disable_two_factor, accounts.replace_recovery_codes])
def test_turning_off_or_replacing_codes_while_two_factor_is_off_is_a_state_error(
    engine: Engine, wall: None, clock: FakeClock, change: Any
) -> None:
    _old, caller = signed_in(engine, clock)
    with pytest.raises(TwoFactorStateError):
        change(engine, Throttle(clock), caller, OWNER_PASSWORD, code(), CLIENT)
    assert second_factor.recovery_codes_left(engine, 1) == 0
    assert sessions(engine) == 1


OTHER_SEED = "MFRGGZDFMZTWQ2LKNNWG23TPOBYXE43U"


def changed_meanwhile_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and "changed_meanwhile" in r.getMessage()
    ]


@pytest.mark.parametrize(
    ("column", "raced"),
    [("password_hash", "raced"), ("totp_pending_secret", OTHER_SEED)],
)
def test_a_change_racing_the_confirmation_turns_nothing_on(
    engine: Engine,
    wall: None,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    column: str,
    raced: str,
) -> None:
    caplog.set_level(logging.INFO, logger="app.auth")
    old, caller = signed_in(engine, clock)
    sql(engine, "UPDATE app_user SET totp_pending_secret = ?", SENTINEL_SEED)
    real = second_factor.pending_step

    def other_change_lands_first(factor: second_factor.Factor, typed: str) -> int:
        step = real(factor, typed)
        sql(engine, f"UPDATE app_user SET {column} = ?", raced)
        return step

    monkeypatch.setattr(second_factor, "pending_step", other_change_lands_first)
    with pytest.raises(TwoFactorStateError, match="changed"):
        accounts.confirm_two_factor(engine, Throttle(clock), caller, OWNER_PASSWORD, code(), CLIENT)
    [(secret, last_step, failures_now)] = sql(
        engine, "SELECT totp_secret, totp_last_step, totp_failures FROM app_user"
    )
    assert (secret, last_step, failures_now) == (None, None, 0)
    assert sql(engine, f"SELECT {column} FROM app_user") == [(raced,)]
    assert second_factor.recovery_codes_left(engine, 1) == 0
    assert credentials.resolve(engine, old, "session") is not None
    assert sessions(engine) == 1
    assert changed_meanwhile_lines(caplog) == [
        "change refused reason=changed_meanwhile action=turn_on user_id=1"
    ]
    assert SENTINEL_SEED not in caplog.text and code() not in caplog.text


def test_with_two_factor_on_a_password_change_needs_a_right_code(
    engine: Engine, wall: None, clock: FakeClock
) -> None:
    _old, caller = signed_in(engine, clock)
    turn_on(engine)
    for typed, word in ((None, "CODE_REQUIRED"), (WRONG_CODE, None)):
        with pytest.raises(ChangeCodeError) as refused:
            accounts.change_password(
                engine, Throttle(clock), caller, OWNER_PASSWORD, NEW_PASSWORD, CLIENT, typed
            )
        assert refused.value.code == word
    assert sql(engine, "SELECT password_hash FROM app_user") == [(cheap_owner_hash(),)]
    accounts.change_password(
        engine, Throttle(clock), caller, OWNER_PASSWORD, NEW_PASSWORD, CLIENT, code()
    )
    assert sql(engine, "SELECT password_hash FROM app_user") != [(cheap_owner_hash(),)]


def test_with_two_factor_on_only_an_admin_token_needs_a_code(
    engine: Engine, wall: None, clock: FakeClock
) -> None:
    _old, caller = signed_in(engine, clock)
    turn_on(engine)
    admin = TokenRequest("admin script", Scope.ADMIN)
    with pytest.raises(ChangeCodeError) as refused:
        accounts.create_api_token(engine, Throttle(clock), caller, admin, OWNER_PASSWORD, CLIENT)
    assert refused.value.code == "CODE_REQUIRED"
    assert sql(engine, "SELECT count(*) FROM app_token WHERE kind = 'token'") == [(0,)]
    for scope in (Scope.READ, Scope.RUN):
        request = TokenRequest(f"{scope.word} script", scope)
        accounts.create_api_token(engine, Throttle(clock), caller, request, None, CLIENT)
    accounts.create_api_token(
        engine, Throttle(clock), caller, admin, OWNER_PASSWORD, CLIENT, code()
    )
    scopes = sql(engine, "SELECT scope FROM app_token WHERE kind = 'token' ORDER BY id")
    assert scopes == [("read",), ("run",), ("admin",)]


@pytest.mark.parametrize("typed", [None, WRONG_CODE])
def test_a_weaker_hash_is_replaced_only_once_the_code_has_passed_too(
    engine: Engine, wall: None, clock: FakeClock, monkeypatch: pytest.MonkeyPatch, typed: str | None
) -> None:
    weaker = passwords.hash_password(OWNER_PASSWORD)
    monkeypatch.setattr(passwords, "N_LOG2", 11)
    sql(engine, "UPDATE app_user SET password_hash = ?", weaker)
    turn_on(engine)
    with pytest.raises((CodeRequiredError, CodeRefusedError)):
        sign_in(engine, Throttle(clock), typed)
    assert sql(engine, "SELECT password_hash FROM app_user") == [(weaker,)]
    sign_in(engine, Throttle(clock), code())
    [(stored,)] = sql(engine, "SELECT password_hash FROM app_user")
    assert stored.startswith("scrypt$ln=11,")


@pytest.mark.parametrize(
    ("name", "days"), [("   ", 90), ("a\tb", 90), ("x" * 65, 90), ("ok", 0), ("ok", 3651)]
)
def test_a_refused_token_name_or_expiry_never_uses_up_the_code(
    engine: Engine, wall: None, clock: FakeClock, name: str, days: int
) -> None:
    _old, caller = signed_in(engine, clock)
    turn_on(engine)
    bad = TokenRequest(name, Scope.ADMIN, days)
    with pytest.raises(RuleError):
        accounts.create_api_token(
            engine, Throttle(clock), caller, bad, OWNER_PASSWORD, CLIENT, code()
        )
    assert sql(engine, "SELECT totp_last_step FROM app_user") == [(None,)]
    good = TokenRequest("x" * 64, Scope.ADMIN, 3650)
    accounts.create_api_token(engine, Throttle(clock), caller, good, OWNER_PASSWORD, CLIENT, code())


def test_an_unreadable_stored_secret_never_counts_toward_the_throttle(
    engine: Engine, wall: None, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="app.auth")
    turn_on(engine)
    sql(engine, "UPDATE app_user SET totp_secret = ?", SENTINEL_SEED.lower())
    throttle = Throttle(clock)
    for _ in range(7):
        with pytest.raises(CodeRefusedError, match="cannot be read"):
            sign_in(engine, throttle, code())
    warnings = [r for r in caplog.records if "secret unreadable" in r.getMessage()]
    assert len(warnings) == 7 and all(r.levelno == logging.WARNING for r in warnings)
    assert failures(engine) == 0


@pytest.mark.parametrize(
    ("column", "raced"),
    [("totp_secret", OTHER_SEED), ("totp_secret", None), ("password_hash", "raced")],
)
@pytest.mark.parametrize(
    ("change", "action"),
    [
        (accounts.disable_two_factor, "turn_off"),
        (accounts.replace_recovery_codes, "replace_recovery_codes"),
    ],
)
def test_two_factor_changed_after_the_code_was_checked_turns_nothing_off_or_over(
    engine: Engine,
    wall: None,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    change: Any,
    action: str,
    column: str,
    raced: str | None,
) -> None:
    caplog.set_level(logging.INFO, logger="app.auth")
    old, caller = signed_in(engine, clock)
    codes = turn_on(engine)
    hashes = sql(engine, "SELECT code_hash FROM app_recovery_code ORDER BY id")
    real = accounts.reauthenticate

    def changed_meanwhile(*args: Any, **options: Any) -> second_factor.Factor:
        factor = real(*args, **options)
        sql(engine, f"UPDATE app_user SET {column} = ?", raced)
        return factor

    monkeypatch.setattr(accounts, "reauthenticate", changed_meanwhile)
    with pytest.raises(TwoFactorStateError, match="changed meanwhile"):
        change(engine, Throttle(clock), caller, OWNER_PASSWORD, code(), CLIENT)
    assert sql(engine, f"SELECT {column} FROM app_user") == [(raced,)]
    if column == "password_hash":
        assert sql(engine, "SELECT totp_secret FROM app_user") == [(SENTINEL_SEED,)]
    assert sql(engine, "SELECT code_hash FROM app_recovery_code ORDER BY id") == hashes
    assert credentials.resolve(engine, old, "session") is not None
    assert sessions(engine) == 1
    assert changed_meanwhile_lines(caplog) == [
        f"change refused reason=changed_meanwhile action={action} user_id=1"
    ]
    hidden = [SENTINEL_SEED, OTHER_SEED, *codes]
    assert not any(h in caplog.text for h in hidden)


def account_state(engine: Engine) -> list[list[tuple[Any, ...]]]:
    return [
        sql(engine, "SELECT password_hash, totp_secret, totp_last_step FROM app_user"),
        sql(engine, "SELECT code_hash FROM app_recovery_code ORDER BY id"),
        sql(engine, "SELECT id, kind, revoked_at FROM app_token ORDER BY id"),
    ]


def reauth_change(path: str, engine: Engine, clock: FakeClock, caller: Caller, typed: str) -> Any:
    """One change through the re-authentication path named, with the right password."""
    throttle = Throttle(clock)
    if path == "change_password":
        return accounts.change_password(
            engine, throttle, caller, OWNER_PASSWORD, OWNER_PASSWORD + " x", CLIENT, typed
        )
    if path == "create_api_token":
        request = TokenRequest("admin script", Scope.ADMIN)
        return accounts.create_api_token(
            engine, throttle, caller, request, OWNER_PASSWORD, CLIENT, typed
        )
    if path == "disable_two_factor":
        return accounts.disable_two_factor(engine, throttle, caller, OWNER_PASSWORD, typed, CLIENT)
    return accounts.replace_recovery_codes(engine, throttle, caller, OWNER_PASSWORD, typed, CLIENT)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("change_password", "change_password"),
        ("create_api_token", "create_api_token"),
        ("replace_recovery_codes", "disable_two_factor"),
        ("replace_recovery_codes", "replace_recovery_codes"),
    ],
)
def test_a_code_that_confirmed_a_change_is_used_up_and_never_confirms_another(
    engine: Engine, wall: None, clock: FakeClock, first: str, second: str
) -> None:
    _old, caller = signed_in(engine, clock)
    turn_on(engine)
    done = reauth_change(first, engine, clock, caller, code())
    if first != "create_api_token":
        found = credentials.resolve(engine, done[-2], "session")
        assert found is not None
        caller = found
    if first == "change_password":
        # Put the old password back: reauth_change confirms with it.
        sql(engine, "UPDATE app_user SET password_hash = ?", cheap_owner_hash())
    before = account_state(engine)
    with pytest.raises(ChangeCodeError, match="already used"):
        reauth_change(second, engine, clock, caller, code())
    assert account_state(engine) == before


def test_a_recovery_code_that_confirmed_a_change_never_confirms_another(
    engine: Engine, wall: None, clock: FakeClock
) -> None:
    _old, caller = signed_in(engine, clock)
    codes = turn_on(engine)
    reauth_change("create_api_token", engine, clock, caller, codes[0])
    before = account_state(engine)
    assert second_factor.recovery_codes_left(engine, 1) == 9
    with pytest.raises(ChangeCodeError, match="wrong two-factor code"):
        reauth_change("create_api_token", engine, clock, caller, codes[0])
    assert account_state(engine) == before
    reauth_change("create_api_token", engine, clock, caller, codes[1])
