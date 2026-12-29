# Standard library
import logging
from contextlib import AbstractContextManager
from datetime import timedelta
from typing import Any

# Third party
import pytest
from sqlalchemy import Connection, CursorResult, Engine
from sqlalchemy.exc import OperationalError

from app.db.app_models import as_text

# Internal
from app.db.session import write
from app.services.auth import credentials, scopes
from app.services.auth.credentials import Caller, TokenRequest
from app.services.auth.errors import (
    AccountChangedError,
    AuthError,
    CurrentPasswordError,
    ForbiddenError,
    RuleError,
    ScopeTooWideError,
)
from app.services.auth.scopes import Scope
from tests.services.auth.conftest import START, Now, sql
from tests.support import SHAPE_BODY, cheap_owner_hash

USER_ID = 1
LIFETIMES = [
    pytest.param(False, timedelta(hours=1), timedelta(hours=24), id="session"),
    pytest.param(True, timedelta(days=7), timedelta(days=30), id="remember-me"),
]


def start_session(engine: Engine, remember: bool = False) -> str:
    secret = credentials.issue_session(
        engine, USER_ID, cheap_owner_hash(), remember=remember, ip="192.0.2.1", user_agent="test"
    )
    assert secret is not None
    return secret


def insert_session(engine: Engine, remember: bool = False) -> str:
    """A session written without the pruning a login does first."""
    with write(engine) as connection:
        secret = credentials.insert_session(
            connection, USER_ID, remember=remember, ip=None, user_agent=None
        )
    assert secret is not None
    return secret


def new_token(engine: Engine, scope: Scope = Scope.READ, days: int = 90) -> str:
    secret, _row = credentials.create_token(
        engine, USER_ID, TokenRequest("script", scope, days), via="test"
    )
    return secret


@pytest.mark.parametrize(("remember", "idle", "_absolute"), LIFETIMES)
def test_a_session_ends_after_its_idle_lifetime_and_not_a_second_before(
    engine: Engine, now: Now, remember: bool, idle: timedelta, _absolute: timedelta
) -> None:
    kept, dropped = start_session(engine, remember), start_session(engine, remember)
    now.move(seconds=idle.total_seconds() - 1)
    assert credentials.resolve(engine, kept, "session") is not None
    now.move(seconds=1)
    assert credentials.resolve(engine, dropped, "session") is None
    # The one used a second before its idle limit got a fresh idle period.
    assert credentials.resolve(engine, kept, "session") is not None


@pytest.mark.parametrize(("remember", "idle", "absolute"), LIFETIMES)
def test_a_session_in_constant_use_still_ends_at_its_absolute_lifetime(
    engine: Engine, now: Now, remember: bool, idle: timedelta, absolute: timedelta
) -> None:
    secret = start_session(engine, remember)
    step = idle - timedelta(minutes=1)
    while now.at + step < START + absolute:
        now.move(seconds=step.total_seconds())
        assert credentials.resolve(engine, secret, "session") is not None
    now.at = START + absolute - timedelta(seconds=1)
    assert credentials.resolve(engine, secret, "session") is not None
    now.at = START + absolute
    assert credentials.resolve(engine, secret, "session") is None


def test_last_used_is_rewritten_a_full_minute_on_and_not_a_second_sooner(
    engine: Engine, now: Now
) -> None:
    secret = start_session(engine)
    last_used = "SELECT last_used_at FROM app_token WHERE kind = 'session'"
    now.move(seconds=59)
    assert credentials.resolve(engine, secret, "session") is not None
    assert sql(engine, last_used) == [(as_text(START),)]
    now.move(seconds=1)
    assert credentials.resolve(engine, secret, "session") is not None
    assert sql(engine, last_used) == [(as_text(START + timedelta(seconds=60)),)]


def test_a_request_within_the_minute_opens_no_write_transaction(
    engine: Engine, now: Now, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Every write takes the database's one write lock, so a request that has nothing to
    # record must not ask for it.
    secret = start_session(engine)
    writes: list[int] = []

    def counted(target: Engine) -> AbstractContextManager[Connection]:
        writes.append(1)
        return write(target)

    monkeypatch.setattr("app.services.auth.credentials.write", counted)
    now.move(seconds=59)
    assert credentials.resolve(engine, secret, "session") is not None
    assert writes == []
    now.move(seconds=1)
    assert credentials.resolve(engine, secret, "session") is not None
    assert writes == [1]


def test_a_token_is_marked_used_on_its_first_request(engine: Engine, now: Now) -> None:
    secret = new_token(engine)
    assert sql(engine, "SELECT last_used_at FROM app_token") == [(None,)]
    assert credentials.resolve(engine, secret, "token") is not None
    assert sql(engine, "SELECT last_used_at FROM app_token") == [(as_text(START),)]


def test_every_login_gets_a_new_secret_and_its_own_row(engine: Engine) -> None:
    first, second = start_session(engine), start_session(engine)
    assert first != second
    assert sql(engine, "SELECT count(*) FROM app_token WHERE kind = 'session'") == [(2,)]
    stored = {row[0] for row in sql(engine, "SELECT token_hash FROM app_token")}
    assert first not in stored and second not in stored


def test_pruning_drops_ended_sessions_and_keeps_live_ones_and_tokens(
    engine: Engine, now: Now
) -> None:
    now.at = START - timedelta(days=31)
    stale_but_used = insert_session(engine, remember=True)
    expired_token = new_token(engine, days=1)
    now.at = START - timedelta(days=8)
    insert_session(engine, remember=True)  # idle past 7 days
    now.at = START - timedelta(days=2)
    remembered = insert_session(engine, remember=True)
    now.at = START - timedelta(hours=2)
    insert_session(engine)  # idle past 1 hour
    now.at = START - timedelta(minutes=30)
    recent = insert_session(engine)
    # Used an hour ago, so only its 30-day absolute lifetime has run out.
    sql(
        engine,
        "UPDATE app_token SET last_used_at = ? WHERE id = 1",
        as_text(START - timedelta(hours=1)),
    )
    now.at = START
    with write(engine) as connection:
        assert credentials.prune_sessions(connection) == 3
    assert credentials.resolve(engine, remembered, "session") is not None
    assert credentials.resolve(engine, recent, "session") is not None
    assert credentials.resolve(engine, stale_but_used, "session") is None
    assert sql(engine, "SELECT kind, count(*) FROM app_token GROUP BY kind") == [
        ("session", 2),
        ("token", 1),
    ]
    assert credentials.resolve(engine, expired_token, "token") is None


@pytest.mark.parametrize(
    ("remember", "idle", "ended"),
    [
        pytest.param(True, timedelta(hours=2), False, id="remember-idle-2h"),
        pytest.param(
            True, timedelta(days=7) - timedelta(seconds=1), False, id="remember-idle-7d-1s"
        ),
        pytest.param(True, timedelta(days=7), True, id="remember-idle-7d"),
        pytest.param(False, timedelta(hours=1) - timedelta(seconds=1), False, id="idle-1h-1s"),
        pytest.param(False, timedelta(hours=1), True, id="idle-1h"),
    ],
)
def test_pruning_ends_a_session_at_exactly_its_own_idle_lifetime(
    engine: Engine, now: Now, remember: bool, idle: timedelta, ended: bool
) -> None:
    secret = insert_session(engine, remember)
    now.move(seconds=idle.total_seconds())
    with write(engine) as connection:
        assert credentials.prune_sessions(connection) == int(ended)
    assert sql(engine, "SELECT count(*) FROM app_token") == [(0 if ended else 1,)]
    if not ended:
        assert credentials.resolve(engine, secret, "session") is not None


def add_second_account(engine: Engine) -> int:
    """Another admin account written straight into the table; the services allow only one."""
    sql(
        engine,
        "INSERT INTO app_user (username, username_key, password_hash, role, "
        "password_changed_at, created_at, updated_at) "
        "VALUES ('other', 'other', 'x', 'admin', 't', 't', 't')",
    )
    return 2


def test_the_token_list_holds_every_accounts_tokens_unless_one_is_named(engine: Engine) -> None:
    other = add_second_account(engine)
    new_token(engine)
    credentials.create_token(engine, other, TokenRequest("theirs", Scope.READ), via="test")
    every = [(row["user_id"], row["name"]) for row in credentials.list_tokens(engine)]
    assert every == [(USER_ID, "script"), (other, "theirs")]
    assert [row["name"] for row in credentials.list_tokens(engine, USER_ID)] == ["script"]
    assert [row["name"] for row in credentials.list_tokens(engine, other)] == ["theirs"]


def test_revoking_another_accounts_token_finds_nothing_and_leaves_it_live(engine: Engine) -> None:
    other = add_second_account(engine)
    theirs, row = credentials.create_token(
        engine, other, TokenRequest("theirs", Scope.READ), via="test"
    )
    assert credentials.revoke_token(engine, row["id"], USER_ID, via="test") is False
    assert credentials.resolve(engine, theirs, "token") is not None
    assert credentials.revoke_token(engine, row["id"], other, via="test") is True
    assert credentials.resolve(engine, theirs, "token") is None


def test_a_login_prunes_ended_sessions_in_the_same_transaction(engine: Engine, now: Now) -> None:
    start_session(engine)
    now.move(hours=2)
    start_session(engine)
    assert sql(engine, "SELECT count(*) FROM app_token") == [(1,)]


@pytest.mark.parametrize(
    "tamper",
    [
        "UPDATE app_token SET scope = 'superuser'",
        "UPDATE app_token SET scope = 'ADMIN'",
        "UPDATE app_user SET role = 'root'",
        "UPDATE app_token SET revoked_at = '2026-12-28T12:00:00+00:00'",
        "UPDATE app_token SET expires_at = 'never'",
        "UPDATE app_token SET expires_at = NULL",
        "UPDATE app_token SET kind = 'session'",
        "DELETE FROM app_user",
    ],
)
def test_a_row_with_an_unknown_word_or_unreadable_time_denies(engine: Engine, tamper: str) -> None:
    secret = new_token(engine, Scope.ADMIN)
    assert credentials.resolve(engine, secret, "token") is not None
    sql(engine, tamper)
    assert credentials.resolve(engine, secret, "token") is None


def test_a_session_row_relabelled_as_a_token_no_longer_works_as_a_cookie(engine: Engine) -> None:
    # The secret shapes differ too; the kind column is checked anyway, as rows are untrusted.
    secret = start_session(engine)
    assert credentials.resolve(engine, secret, "session") is not None
    sql(engine, "UPDATE app_token SET kind = 'token'")
    assert credentials.resolve(engine, secret, "session") is None


def test_a_token_expires_at_its_time(engine: Engine, now: Now) -> None:
    secret = new_token(engine, days=1)
    now.move(days=1, seconds=-1)
    assert credentials.resolve(engine, secret, "token") is not None
    now.move(seconds=1)
    assert credentials.resolve(engine, secret, "token") is None


@pytest.mark.parametrize(
    ("authorization", "cookie_kind", "found"),
    [
        ("token", None, "token"),
        (None, "session", "session"),
        ("token", "session", "token"),
        ("Bearer nha_not-a-real-token", "session", None),
        ("Basic dXNlcjpwYXNz", "session", None),
        ("", "session", None),
        ("session-as-bearer", None, None),
        (None, "token-as-cookie", None),
    ],
)
def test_the_authorization_header_decides_and_never_falls_back_to_the_cookie(
    engine: Engine, authorization: str | None, cookie_kind: str | None, found: str | None
) -> None:
    token, session = new_token(engine), start_session(engine)
    header = {
        "token": f"Bearer {token}",
        "session-as-bearer": f"Bearer {session}",
        None: None,
    }.get(authorization, authorization)
    cookie = {"session": session, "token-as-cookie": token, None: None}[cookie_kind]
    caller = credentials.authenticate(engine, header, cookie)
    assert (caller.kind if caller else None) == found


def test_a_new_token_expires_in_90_days_unless_told_otherwise(engine: Engine) -> None:
    _secret, row = credentials.create_token(
        engine, USER_ID, TokenRequest("script", Scope.RUN), via="test"
    )
    assert row["expires_at"] == as_text(START + timedelta(days=90))
    assert (row["scope"], row["name"], row["revoked_at"]) == ("run", "script", None)


@pytest.mark.parametrize(("days", "ok"), [(0, False), (1, True), (3650, True), (3651, False)])
def test_a_token_expires_in_1_to_3650_days(engine: Engine, days: int, ok: bool) -> None:
    request = TokenRequest("script", Scope.READ, days)
    if ok:
        _secret, row = credentials.create_token(engine, USER_ID, request, via="test")
        assert row["expires_at"] == as_text(START + timedelta(days=days))
    else:
        with pytest.raises(RuleError, match="1 to 3650 days"):
            credentials.create_token(engine, USER_ID, request, via="test")


@pytest.mark.parametrize("name", ["", "   ", "x" * 65, "tab\there", "line\nbreak"])
def test_a_token_name_must_be_1_to_64_printable_characters(engine: Engine, name: str) -> None:
    with pytest.raises(RuleError, match="1 to 64 printable") as caught:
        credentials.create_token(engine, USER_ID, TokenRequest(name, Scope.READ), via="test")
    assert not name.strip() or name not in str(caught.value)
    assert sql(engine, "SELECT count(*) FROM app_token") == [(0,)]


def test_a_token_cannot_be_wider_than_its_owners_role(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(scopes.ROLE_SCOPES, "viewer", Scope.READ)
    sql(engine, "UPDATE app_user SET role = 'viewer'")
    with pytest.raises(ScopeTooWideError, match="more than the read scope"):
        new_token(engine, Scope.RUN)
    assert sql(engine, "SELECT count(*) FROM app_token") == [(0,)]
    caller = credentials.resolve(engine, new_token(engine, Scope.READ), "token")
    assert caller is not None and caller.scope is Scope.READ


def test_a_token_from_before_a_role_narrowed_is_capped_at_the_new_role(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = new_token(engine, Scope.ADMIN)
    monkeypatch.setitem(scopes.ROLE_SCOPES, "viewer", Scope.READ)
    sql(engine, "UPDATE app_user SET role = 'viewer'")
    caller = credentials.resolve(engine, secret, "token")
    assert caller is not None and caller.scope is Scope.READ


def test_the_token_list_shows_no_secret_and_no_hash(engine: Engine) -> None:
    secret = new_token(engine)
    [row] = credentials.list_tokens(engine)
    assert "token_hash" not in row and "token" not in row
    assert all(secret not in str(value) for value in row.values())
    assert secret.startswith(row["display_prefix"]) and len(row["display_prefix"]) == 12


def test_revoking_a_token_takes_effect_at_once_and_a_second_revoke_finds_nothing(
    engine: Engine,
) -> None:
    secret = new_token(engine)
    assert credentials.resolve(engine, secret, "token") is not None
    assert credentials.revoke_token(engine, 1, via="test") is True
    assert credentials.resolve(engine, secret, "token") is None
    assert credentials.revoke_token(engine, 1, via="test") is False
    assert [row["revoked_at"] for row in credentials.list_tokens(engine)] == [as_text(START)]


def test_revoke_token_never_touches_a_session(engine: Engine) -> None:
    secret = start_session(engine)
    assert credentials.revoke_token(engine, 1, via="test") is False
    assert credentials.resolve(engine, secret, "session") is not None


def tokens(engine: Engine) -> int:
    count: int = sql(engine, "SELECT count(*) FROM app_token WHERE kind = 'token'")[0][0]
    return count


@pytest.mark.parametrize(
    "verified",
    [("not the hash", None), (None, "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ")],
    ids=["password", "two-factor"],
)
def test_a_token_whose_verified_account_changed_is_refused_and_writes_nothing(
    engine: Engine, verified: tuple[str | None, str | None]
) -> None:
    password_hash, secret = verified
    clauses = credentials.unchanged(1, password_hash or cheap_owner_hash(), secret)
    with pytest.raises(AccountChangedError, match="your account changed"):
        credentials.create_token(
            engine, 1, TokenRequest("s", Scope.ADMIN), via="test", verified=clauses
        )
    assert tokens(engine) == 0


def test_a_token_is_written_when_the_verified_account_is_unchanged_or_nothing_was_verified(
    engine: Engine,
) -> None:
    clauses = credentials.unchanged(1, cheap_owner_hash(), None)
    credentials.create_token(
        engine, 1, TokenRequest("a", Scope.ADMIN), via="test", verified=clauses
    )
    credentials.create_token(engine, 1, TokenRequest("b", Scope.ADMIN), via="test")
    assert tokens(engine) == 2


def test_an_account_change_is_forbidden_and_not_a_wrong_password() -> None:
    error = AccountChangedError()
    assert isinstance(error, ForbiddenError) and not isinstance(error, CurrentPasswordError)
    assert not hasattr(error, "code")


def stored_as(engine: Engine, text: str) -> None:
    """A live read credential whose stored hash is the hash of text."""
    new_token(engine)
    sql(
        engine, "UPDATE app_token SET token_hash = ? WHERE kind = 'token'", credentials.digest(text)
    )


def test_a_credential_from_before_the_rename_still_resolves_and_an_unknown_one_does_not(
    engine: Engine,
) -> None:
    legacy = "nha_" + SHAPE_BODY
    stored_as(engine, legacy)
    found = credentials.resolve(engine, legacy, "token")
    assert found is not None and found.scope is Scope.READ
    assert credentials.resolve(engine, "nha_" + SHAPE_BODY[::-1], "token") is None


@pytest.mark.parametrize("text", ["xyz_" + SHAPE_BODY, SHAPE_BODY, "bxs" + SHAPE_BODY + "_"])
def test_a_credential_without_either_prefix_is_refused_even_with_its_hash_stored(
    engine: Engine, text: str
) -> None:
    stored_as(engine, text)
    assert credentials.resolve(engine, text, "token") is None


def test_a_credential_with_the_new_prefix_and_its_hash_stored_resolves(engine: Engine) -> None:
    current = "bxs_" + SHAPE_BODY
    stored_as(engine, current)
    assert credentials.resolve(engine, current, "token") is not None


def test_a_new_credential_carries_the_new_prefix_in_full_and_in_its_listed_prefix(
    engine: Engine,
) -> None:
    made, row = credentials.create_token(engine, 1, TokenRequest("s", Scope.READ), via="test")
    assert made.startswith("bxs_") and len(made) == 47
    assert row["display_prefix"] == made[:12] and row["display_prefix"].startswith("bxs_")
    assert credentials.resolve(engine, made, "token") is not None


def rotate(engine: Engine, caller: Caller) -> tuple[str, bool, int]:
    with write(engine) as connection:
        return credentials.rotate_sessions(connection, caller, ip="192.0.2.1", user_agent="test")


def test_rotating_replaces_every_session_with_one_keeping_the_callers_remember_me(
    engine: Engine,
) -> None:
    other = insert_session(engine)
    caller = credentials.resolve(engine, insert_session(engine, remember=True), "session")
    assert caller is not None
    secret, remember, ended = rotate(engine, caller)
    assert (remember, ended) == (True, 2)
    assert credentials.resolve(engine, other, "session") is None
    assert sql(engine, "SELECT remember FROM app_token WHERE kind = 'session'") == [(1,)]
    assert credentials.resolve(engine, secret, "session") is not None


def crafted_credential(engine: Engine, owner: str) -> int:
    """The id of a credential row that is not a live session of USER_ID: a token, a row that is
    gone, or another account's session.
    """
    if owner == "token":
        new_token(engine)
        found: int = sql(engine, "SELECT id FROM app_token WHERE kind = 'token'")[0][0]
        return found
    if owner == "ended":
        return 99
    other = add_second_account(engine)
    with write(engine) as connection:
        credentials.insert_session(connection, other, remember=True, ip=None, user_agent=None)
    found = sql(engine, "SELECT id FROM app_token WHERE user_id = ?", other)[0][0]
    return found


CRAFTED = ["token", "ended", "other_account"]


@pytest.mark.parametrize("owner", CRAFTED)
def test_rotating_without_the_callers_own_live_session_row_is_refused_and_writes_nothing(
    engine: Engine, caplog: pytest.LogCaptureFixture, owner: str
) -> None:
    caplog.set_level(logging.INFO, logger="app.auth")
    kept = insert_session(engine)
    credential_id = crafted_credential(engine, owner)
    before = sql(engine, "SELECT * FROM app_token ORDER BY id")
    caller = Caller(USER_ID, "owner", credential_id, "session", Scope.ADMIN)
    with pytest.raises(AuthError) as refused:
        rotate(engine, caller)
    assert type(refused.value) is AuthError
    assert str(refused.value) == "your session ended; sign in again"
    assert sql(engine, "SELECT * FROM app_token ORDER BY id") == before
    assert credentials.resolve(engine, kept, "session") is not None
    assert "change refused reason=session_ended user_id=1" in caplog.text


@pytest.mark.parametrize("remember", [False, True])
def test_a_live_session_gives_its_remember_me_choice(engine: Engine, remember: bool) -> None:
    caller = credentials.resolve(engine, insert_session(engine, remember=remember), "session")
    assert caller is not None
    with engine.connect() as connection:
        assert credentials.live_session(connection, caller) is remember


@pytest.mark.parametrize("owner", CRAFTED)
def test_a_credential_that_is_not_the_callers_live_session_is_an_ended_session(
    engine: Engine, caplog: pytest.LogCaptureFixture, owner: str
) -> None:
    caller = Caller(USER_ID, "owner", crafted_credential(engine, owner), "session", Scope.ADMIN)
    caplog.set_level(logging.INFO, logger="app.auth")
    caplog.clear()
    with engine.connect() as connection, pytest.raises(AuthError, match="sign in again"):
        credentials.live_session(connection, caller)
    assert caplog.messages == ["change refused reason=session_ended user_id=1"]


def test_a_token_for_a_session_is_written_only_while_that_session_is_live(
    engine: Engine,
) -> None:
    caller = credentials.resolve(engine, insert_session(engine), "session")
    assert caller is not None
    request = TokenRequest("admin script", Scope.ADMIN)
    credentials.create_token(engine, USER_ID, request, via="test", session=caller)
    assert tokens(engine) == 1
    credentials.end_every_session(engine, USER_ID)
    with pytest.raises(AuthError, match="sign in again"):
        credentials.create_token(engine, USER_ID, request, via="test", session=caller)
    assert tokens(engine) == 1
    # Without a session to check, as for a narrower token, none is needed.
    credentials.create_token(engine, USER_ID, request, via="test")
    assert tokens(engine) == 2


def test_a_new_tokens_row_comes_from_the_insert_without_reading_the_list_back(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    listed = credentials.list_tokens

    def unreadable(*_args: object, **_options: object) -> list[dict[str, Any]]:
        raise OperationalError("SELECT app_token", None, Exception("database is locked"))

    monkeypatch.setattr(credentials, "list_tokens", unreadable)
    secret, row = credentials.create_token(
        engine, USER_ID, TokenRequest("script", Scope.RUN, 30), via="test"
    )
    [stored] = listed(engine)
    assert list(row.items()) == list(stored.items())
    assert (row["name"], row["scope"], row["last_used_at"], row["revoked_at"]) == (
        "script",
        "run",
        None,
        None,
    )
    assert secret.startswith(row["display_prefix"])
    assert credentials.resolve(engine, secret, "token") is not None


def test_a_token_row_that_cannot_be_fetched_from_the_insert_is_never_written(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unfetchable(*_args: object) -> Any:
        raise OperationalError("INSERT INTO app_token", None, Exception("disk I/O error"))

    monkeypatch.setattr(CursorResult, "mappings", unfetchable)
    with pytest.raises(OperationalError):
        credentials.create_token(engine, USER_ID, TokenRequest("script", Scope.READ), via="test")
    monkeypatch.undo()
    assert tokens(engine) == 0
