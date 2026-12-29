"""Sign-in and account changes when the typed code, the database or the account are not as
expected: spaced or blank codes, a failed rehash, a session ended or an account changed
between the checks and the write.
"""

# Standard library
import logging
from typing import Any

# Third party
import pytest
from sqlalchemy import Connection, Engine, delete, update
from sqlalchemy.exc import OperationalError

# Internal
from app.db.app_models import AppRecoveryCode, AppUser
from app.services.auth import accounts, credentials, passwords, second_factor, totp
from app.services.auth.credentials import Caller, TokenRequest
from app.services.auth.errors import (
    AccountChangedError,
    AuthError,
    BusyError,
    ChangeCodeError,
    CodeRefusedError,
    CodeRequiredError,
    LoginFailedError,
)
from app.services.auth.scopes import Scope
from app.services.auth.throttle import Throttle
from tests.conftest import AT, SENTINEL_SEED, FakeClock, code
from tests.services.auth.conftest import sql, turn_on
from tests.services.auth.test_accounts import (
    CLIENT,
    NEW_PASSWORD,
    OTHER_SEED,
    TWO_FACTOR_COLUMNS,
    changed_meanwhile_lines,
    failures,
    sessions,
    sign_in,
    signed_in,
)
from tests.services.auth.test_credentials import crafted_credential
from tests.support import OWNER, OWNER_PASSWORD, cheap_owner_hash

SPACED = ["{0} {1}", " {0}{1} ", "\t{0} {1}\n", "{0}-{1}", "{0}\t{1}"]


@pytest.mark.parametrize("form", SPACED)
def test_a_code_typed_with_whitespace_or_dashes_signs_in_uncounted(
    engine: Engine, wall: None, clock: FakeClock, form: str
) -> None:
    turn_on(engine)
    right = code()
    secret = sign_in(engine, Throttle(clock), form.format(right[:3], right[3:]))
    assert credentials.resolve(engine, secret, "session") is not None
    assert failures(engine) == 0


@pytest.mark.parametrize("form", ["{0} {1} 7", "{0}.{1}", "{0}_{1}"])
def test_a_code_with_an_extra_digit_or_another_character_inside_is_wrong_and_counted(
    engine: Engine, wall: None, clock: FakeClock, form: str
) -> None:
    turn_on(engine)
    right = code()
    with pytest.raises(CodeRefusedError, match="wrong two-factor code"):
        sign_in(engine, Throttle(clock), form.format(right[:3], right[3:]))
    assert (failures(engine), sessions(engine)) == (1, 0)


def test_a_recovery_code_with_dashes_spaces_and_surrounding_whitespace_signs_in(
    engine: Engine, wall: None, clock: FakeClock
) -> None:
    codes = turn_on(engine)
    dashed = "-".join(codes[0][i : i + 5] for i in range(0, 26, 5))
    sign_in(engine, Throttle(clock), f"\t {dashed.replace('-', ' ', 1)}\n")
    lines = "\n".join(codes[1][i : i + 5] for i in range(0, 26, 5))
    sign_in(engine, Throttle(clock), lines.replace("\n", "\t", 1).replace("\n", " -", 1))
    assert (sessions(engine), failures(engine)) == (2, 0)
    assert second_factor.recovery_codes_left(engine, 1) == 8


@pytest.mark.parametrize("typed", ["", "   "])
def test_a_blank_code_at_sign_in_is_a_missing_code_and_counts(
    engine: Engine, wall: None, clock: FakeClock, typed: str
) -> None:
    turn_on(engine)
    with pytest.raises(CodeRequiredError) as refused:
        sign_in(engine, Throttle(clock), typed)
    assert str(refused.value) == "this account needs its two-factor code"
    assert (failures(engine), sessions(engine)) == (1, 0)


@pytest.mark.parametrize(
    ("typed", "word"), [("", "CODE_REQUIRED"), ("   ", "CODE_REQUIRED"), ("1", None)]
)
def test_a_blank_code_confirming_a_change_is_missing_and_a_wrong_one_is_wrong(
    engine: Engine, wall: None, clock: FakeClock, typed: str, word: str | None
) -> None:
    _old, caller = signed_in(engine, clock)
    turn_on(engine)
    with pytest.raises(ChangeCodeError) as refused:
        accounts.change_password(
            engine, Throttle(clock), caller, OWNER_PASSWORD, NEW_PASSWORD, CLIENT, typed
        )
    assert refused.value.code == word
    assert sql(engine, "SELECT password_hash FROM app_user") == [(cheap_owner_hash(),)]


@pytest.mark.parametrize(
    ("typed", "word"), [("", "CODE_REQUIRED"), ("   ", "CODE_REQUIRED"), ("1", None)]
)
def test_a_blank_first_code_leaves_two_factor_off_and_the_waiting_secret_in_place(
    engine: Engine, wall: None, clock: FakeClock, typed: str, word: str | None
) -> None:
    _old, caller = signed_in(engine, clock)
    sql(engine, "UPDATE app_user SET totp_pending_secret = ?", SENTINEL_SEED)
    with pytest.raises(ChangeCodeError) as refused:
        accounts.confirm_two_factor(engine, Throttle(clock), caller, OWNER_PASSWORD, typed, CLIENT)
    assert refused.value.code == word
    row = sql(engine, TWO_FACTOR_COLUMNS + " FROM app_user")
    assert row == [(None, SENTINEL_SEED, None, 0)]
    assert second_factor.recovery_codes_left(engine, 1) == 0


def forced_rehash(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(passwords, "needs_rehash", lambda _stored: True)


def busy(_password: str) -> str:
    raise BusyError("no hashing slot")


def locked(*_args: object) -> Any:
    raise OperationalError("UPDATE app_user", None, Exception("database is locked"))


@pytest.mark.parametrize(
    ("target", "name", "fake", "error"),
    [
        (passwords, "hash_password", busy, "BusyError"),
        (accounts, "write", locked, "OperationalError"),
    ],
)
def test_a_failed_rehash_is_logged_and_never_fails_the_sign_in(
    engine: Engine,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    target: Any,
    name: str,
    fake: Any,
    error: str,
) -> None:
    caplog.set_level(logging.INFO, logger="app.auth")
    forced_rehash(monkeypatch)
    monkeypatch.setattr(target, name, fake)
    secret = sign_in(engine, Throttle(clock))
    assert credentials.resolve(engine, secret, "session") is not None
    assert sql(engine, "SELECT password_hash FROM app_user") == [(cheap_owner_hash(),)]
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    [warning] = warnings
    assert warning.startswith(f"password rehash skipped user_id=1 error_type={error} error=")
    assert "login ok user_id=1" in caplog.text
    assert OWNER_PASSWORD not in caplog.text and cheap_owner_hash() not in caplog.text


def test_a_forced_rehash_that_succeeds_writes_the_new_hash(
    engine: Engine, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    forced_rehash(monkeypatch)
    sign_in(engine, Throttle(clock))
    [(stored,)] = sql(engine, "SELECT password_hash FROM app_user")
    assert stored != cheap_owner_hash()
    assert passwords.check_password(OWNER_PASSWORD, stored) is passwords.Check.MATCH


@pytest.mark.parametrize("countable", [True, False])
def test_a_recovery_sign_in_logs_the_codes_left_or_unknown_when_they_cannot_be_counted(
    engine: Engine,
    wall: None,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    countable: bool,
) -> None:
    caplog.set_level(logging.INFO, logger="app.auth")
    codes = turn_on(engine)
    if not countable:
        monkeypatch.setattr(second_factor, "recovery_codes_left", locked)
    secret = sign_in(engine, Throttle(clock), codes[0])
    assert credentials.resolve(engine, secret, "session") is not None
    used = [r for r in caplog.records if "recovery code used" in r.getMessage()]
    if countable:
        assert [(r.levelno, r.getMessage()) for r in used] == [
            (logging.INFO, "recovery code used user_id=1 left=9")
        ]
    else:
        [(level, message)] = [(r.levelno, r.getMessage()) for r in used]
        assert level == logging.WARNING
        assert message.startswith(
            "recovery code used user_id=1 left=unknown error_type=OperationalError error="
        )


class Counted(Throttle):
    """A throttle that also counts the failures and successes reported to it."""

    def __init__(self, clock: FakeClock) -> None:
        super().__init__(clock)
        self.counted = 0
        self.cleared = 0

    def failed(self, ip: str, username: str | None = None) -> None:
        self.counted += 1
        super().failed(ip, username)

    def succeeded(self, ip: str, username: str | None = None) -> None:
        self.cleared += 1
        super().succeeded(ip, username)


ACCOUNT_COLUMNS = (
    "SELECT password_hash, totp_secret, totp_pending_secret, totp_last_step, totp_failures "
    "FROM app_user"
)


def account_rows(engine: Engine) -> list[list[tuple[Any, ...]]]:
    return [
        sql(engine, ACCOUNT_COLUMNS),
        sql(engine, "SELECT code_hash FROM app_recovery_code ORDER BY id"),
        sql(engine, "SELECT id, kind FROM app_token ORDER BY id"),
    ]


def change_with(
    change: str, engine: Engine, throttle: Throttle, caller: Caller, typed: str | None
) -> Any:
    """One change confirmed with the right password and typed."""
    if change == "password":
        return accounts.change_password(
            engine, throttle, caller, OWNER_PASSWORD, NEW_PASSWORD, CLIENT, typed
        )
    if change == "admin_token":
        request = TokenRequest("admin script", Scope.ADMIN)
        return accounts.create_api_token(
            engine, throttle, caller, request, OWNER_PASSWORD, CLIENT, typed
        )
    assert typed is not None
    if change == "confirm":
        return accounts.confirm_two_factor(engine, throttle, caller, OWNER_PASSWORD, typed, CLIENT)
    if change == "disable":
        return accounts.disable_two_factor(engine, throttle, caller, OWNER_PASSWORD, typed, CLIENT)
    return accounts.replace_recovery_codes(engine, throttle, caller, OWNER_PASSWORD, typed, CLIENT)


def refused_as_ended(
    engine: Engine, clock: FakeClock, caller: Caller, change: str, typed: str | None
) -> Counted:
    """The change refused for the ended session, by a throttle holding one earlier failure."""
    throttle = Counted(clock)
    throttle.failed(CLIENT.ip, OWNER)
    with pytest.raises(AuthError) as refused:
        change_with(change, engine, throttle, caller, typed)
    assert type(refused.value) is AuthError
    assert str(refused.value) == "your session ended; sign in again"
    return throttle


@pytest.mark.parametrize("change", ["password", "confirm", "disable", "regenerate", "admin_token"])
def test_a_change_whose_session_ended_meanwhile_is_refused_and_writes_nothing(
    engine: Engine,
    wall: None,
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
    change: str,
) -> None:
    caplog.set_level(logging.INFO, logger="app.auth")
    _old, caller = signed_in(engine, clock)
    if change == "confirm":
        sql(engine, "UPDATE app_user SET totp_pending_secret = ?", SENTINEL_SEED)
    else:
        turn_on(engine)
    credentials.end_every_session(engine, 1)
    before = account_rows(engine)
    throttle = refused_as_ended(engine, clock, caller, change, code())
    assert (throttle.counted, throttle.cleared) == (1, 0)
    assert account_rows(engine) == before
    assert sessions(engine) == 0
    assert "change refused reason=session_ended user_id=1" in caplog.text
    if change != "confirm":
        # The authenticator code was never used up, so it still signs in.
        sign_in(engine, Throttle(clock), code())


@pytest.mark.parametrize("change", ["password", "disable", "regenerate", "admin_token"])
def test_a_recovery_code_sent_with_an_ended_session_is_kept_for_a_sign_in(
    engine: Engine, wall: None, clock: FakeClock, change: str
) -> None:
    _old, caller = signed_in(engine, clock)
    codes = turn_on(engine)
    credentials.end_every_session(engine, 1)
    before = account_rows(engine)
    throttle = refused_as_ended(engine, clock, caller, change, codes[0])
    assert (throttle.counted, throttle.cleared) == (1, 0)
    assert account_rows(engine) == before
    sign_in(engine, Throttle(clock), codes[0])
    assert second_factor.recovery_codes_left(engine, 1) == 9


@pytest.mark.parametrize("change", ["password", "admin_token"])
def test_with_two_factor_off_a_change_whose_session_ended_is_refused_and_writes_nothing(
    engine: Engine, clock: FakeClock, change: str
) -> None:
    _old, caller = signed_in(engine, clock)
    credentials.end_every_session(engine, 1)
    before = account_rows(engine)
    throttle = refused_as_ended(engine, clock, caller, change, None)
    assert (throttle.counted, throttle.cleared) == (1, 0)
    assert account_rows(engine) == before
    sign_in(engine, Throttle(clock))


@pytest.mark.parametrize("owner", ["token", "other_account"])
def test_a_caller_whose_credential_is_not_its_own_session_keeps_the_code_and_changes_nothing(
    engine: Engine, wall: None, clock: FakeClock, owner: str
) -> None:
    turn_on(engine)
    crafted = Caller(1, OWNER, crafted_credential(engine, owner), "session", Scope.ADMIN)
    before = account_rows(engine)
    refused_as_ended(engine, clock, crafted, "password", code())
    assert account_rows(engine) == before


@pytest.mark.parametrize("change", ["password", "disable", "regenerate", "admin_token"])
def test_a_session_ending_while_the_code_is_used_up_refuses_the_change_and_costs_the_code(
    engine: Engine,
    wall: None,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    _old, caller = signed_in(engine, clock)
    turn_on(engine)
    hashes = sql(engine, "SELECT code_hash FROM app_recovery_code ORDER BY id")
    real = second_factor.consume_now

    def ended_first(
        engine: Engine, factor: second_factor.Factor, proof: second_factor.Proof
    ) -> bool:
        credentials.end_every_session(engine, 1)
        return real(engine, factor, proof)

    monkeypatch.setattr(second_factor, "consume_now", ended_first)
    refused_as_ended(engine, clock, caller, change, code())
    # The code is used up before the change's own transaction, which then rolls back whole.
    assert sql(engine, "SELECT password_hash, totp_secret, totp_last_step FROM app_user") == [
        (cheap_owner_hash(), SENTINEL_SEED, totp.step_at(AT))
    ]
    assert sql(engine, "SELECT code_hash FROM app_recovery_code ORDER BY id") == hashes
    assert sql(engine, "SELECT count(*) FROM app_token") == [(0,)]


def change_before_consume(monkeypatch: pytest.MonkeyPatch, column: str, value: object) -> None:
    """Change column in the very transaction that then tries to use the code up."""
    real = second_factor.consume

    def changed_first(connection: Connection, factor: second_factor.Factor, proof: Any) -> bool:
        connection.execute(update(AppUser).values({column: value}))
        return real(connection, factor, proof)

    monkeypatch.setattr(second_factor, "consume", changed_first)


def refused_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if "two-factor code refused" in r.getMessage()]


ACCOUNT_CHANGES = [("password_hash", "changed meanwhile"), ("totp_secret", OTHER_SEED)]


@pytest.mark.parametrize(("column", "value"), ACCOUNT_CHANGES)
def test_a_sign_in_whose_account_changed_before_the_code_was_used_counts_nothing(
    engine: Engine,
    wall: None,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    column: str,
    value: str,
) -> None:
    caplog.set_level(logging.INFO, logger="app.auth")
    turn_on(engine)
    change_before_consume(monkeypatch, column, value)
    throttle = Counted(clock)
    with pytest.raises(LoginFailedError):
        sign_in(engine, throttle, code())
    assert "login failed reason=credentials_changed user_id=1 ip=192.0.2.7" in caplog.text
    assert refused_lines(caplog) == []
    assert (failures(engine), throttle.counted, sessions(engine)) == (0, 0, 0)


@pytest.mark.parametrize(("column", "value"), ACCOUNT_CHANGES)
def test_a_change_whose_account_changed_before_the_code_was_used_counts_nothing(
    engine: Engine,
    wall: None,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    column: str,
    value: str,
) -> None:
    caplog.set_level(logging.INFO, logger="app.auth")
    _old, caller = signed_in(engine, clock)
    turn_on(engine)
    change_before_consume(monkeypatch, column, value)
    throttle = Counted(clock)
    with pytest.raises(AccountChangedError):
        accounts.change_password(
            engine, throttle, caller, OWNER_PASSWORD, NEW_PASSWORD, CLIENT, code()
        )
    assert changed_meanwhile_lines(caplog) == [
        "change refused reason=changed_meanwhile action=reauthenticate user_id=1"
    ]
    assert refused_lines(caplog) == []
    assert (failures(engine), throttle.counted) == (0, 0)
    assert sql(engine, f"SELECT {column} FROM app_user") == [(value,)]


def test_a_replayed_code_is_refused_as_already_used_and_counted(
    engine: Engine, wall: None, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="app.auth")
    turn_on(engine)
    sign_in(engine, Throttle(clock), code())
    throttle = Counted(clock)
    with pytest.raises(CodeRefusedError, match="already used"):
        sign_in(engine, throttle, code())
    assert (failures(engine), throttle.counted, sessions(engine)) == (1, 1, 1)
    assert refused_lines(caplog) == [
        "two-factor code refused reason=replayed user_id=1 ip=192.0.2.7 failures=1"
    ]


def test_a_recovery_code_used_up_meanwhile_is_a_wrong_code_and_counted(
    engine: Engine,
    wall: None,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="app.auth")
    codes = turn_on(engine)
    real = second_factor.consume

    def used_first(connection: Connection, factor: second_factor.Factor, proof: Any) -> bool:
        connection.execute(delete(AppRecoveryCode))
        return real(connection, factor, proof)

    monkeypatch.setattr(second_factor, "consume", used_first)
    throttle = Counted(clock)
    with pytest.raises(CodeRefusedError, match="wrong two-factor code"):
        sign_in(engine, throttle, codes[0])
    assert (failures(engine), throttle.counted, sessions(engine)) == (1, 1, 0)


def test_codes_locked_before_the_code_was_used_are_reported_as_locked(
    engine: Engine,
    wall: None,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="app.auth")
    turn_on(engine)
    change_before_consume(monkeypatch, "totp_failures", 100)
    throttle = Counted(clock)
    with pytest.raises(CodeRefusedError, match="locked after 100"):
        sign_in(engine, throttle, code())
    assert (failures(engine), throttle.counted, sessions(engine)) == (101, 1, 0)
    assert refused_lines(caplog) == [
        "two-factor code refused reason=locked user_id=1 ip=192.0.2.7 failures=101"
    ]
