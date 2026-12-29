"""The account: create it, check a login, change or reset its password.

Hashing always happens before any transaction opens, so a slow scrypt never holds the write
lock. A login costs exactly one scrypt whether or not the username exists.
"""

# Standard library
import logging
import unicodedata
from dataclasses import dataclass
from typing import Any, NoReturn

# Third party
from sqlalchemy import Engine, exists, insert, literal, select, update

# Internal
from app.db.app_models import AppToken, AppUser, as_text
from app.db.session import write
from app.services.auth import credentials, passwords
from app.services.auth.errors import (
    AccountExistsError,
    CurrentPasswordError,
    ForbiddenError,
    LoginFailedError,
    NoAccountError,
    RuleError,
)
from app.services.auth.passwords import Check
from app.services.auth.scopes import Scope
from app.services.auth.throttle import Throttle

log = logging.getLogger("app.auth")

USERNAME_MAX = 64


@dataclass(frozen=True)
class Client:
    """Where a request came from, as stored on its session."""

    ip: str
    user_agent: str | None = None


def username_key(username: str) -> str:
    """What logins match on: casefolded NFC, the same whether or not the name is valid."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", username).casefold())


def checked_username(username: str) -> str:
    """The username in NFC when it meets the rules; RuleError naming the rule if not."""
    username = unicodedata.normalize("NFC", username)
    if not 1 <= len(username) <= USERNAME_MAX:
        raise RuleError(f"a username is 1 to {USERNAME_MAX} characters")
    if username != username.strip():
        raise RuleError("a username cannot start or end with a space")
    if passwords.has_refused_characters(username):
        raise RuleError("a username cannot contain control characters")
    return username


def has_account(engine: Engine) -> bool:
    with engine.connect() as connection:
        return connection.execute(select(AppUser.id).limit(1)).first() is not None


def the_account(engine: Engine) -> tuple[int, str]:
    """The one account's id and username; NoAccountError when there is none yet."""
    with engine.connect() as connection:
        row = connection.execute(
            select(AppUser.id, AppUser.username).order_by(AppUser.id).limit(1)
        ).first()
    if row is None:
        raise NoAccountError("no account exists yet; create one with `user create`")
    return row[0], row[1]


def new_account(username: str, password: str) -> tuple[str, str]:
    """Check a new account's username and password and hash the password, before any write."""
    username = checked_username(username)
    password = passwords.checked_password(password, username)
    return username, passwords.hash_password(password)


def insert_first_account(engine: Engine, username: str, password_hash: str, *, via: str) -> int:
    """Write the first account; AccountExistsError when any account is already there.

    One transaction holding the write lock, so two racing claims cannot both win.
    """
    stamp = as_text(credentials.now())
    values = {
        "username": username,
        "username_key": username_key(username),
        "password_hash": password_hash,
        "role": "admin",
        "password_changed_at": stamp,
        "created_at": stamp,
        "updated_at": stamp,
    }
    only_if_none = select(*(literal(value) for value in values.values())).where(
        ~exists().select_from(AppUser)
    )
    with write(engine) as connection:
        result = connection.execute(insert(AppUser).from_select(list(values), only_if_none))
        user_id = result.lastrowid if result.rowcount == 1 else None
    if user_id is None:
        raise AccountExistsError("an account already exists; use `user reset-password`")
    log.info("account created user_id=%d user=%s via=%s", user_id, username, via)
    return user_id


def check_login(
    engine: Engine, throttle: Throttle, username: str, password: str, client: Client
) -> tuple[int, str]:
    """The account id and its current password hash when the login is right.

    Throttled before any hashing; LoginFailedError, the same for an unknown username and a
    wrong password, otherwise. A hash with weaker parameters is replaced on the way.
    """
    key = username_key(username)
    throttle.check(client.ip, key)
    row = None
    # No account has such a name, and SQLite could not even take it as a parameter.
    if not passwords.has_refused_characters(key):
        with engine.connect() as connection:
            row = connection.execute(
                select(AppUser.id, AppUser.username, AppUser.password_hash).where(
                    AppUser.username_key == key
                )
            ).first()
    if row is None:
        passwords.check_password(password, passwords.dummy_hash())
        _login_failed(throttle, client, key, "unknown_user", "unknown")
    user_id, name, stored = row
    found = passwords.check_password(password, stored)
    if found is Check.UNREADABLE:
        log.warning("stored password hash unreadable; login refused user_id=%d", user_id)
        _login_failed(throttle, client, key, "unreadable_hash", name)
    if found is not Check.MATCH:
        _login_failed(throttle, client, key, "wrong_password", name)
    throttle.succeeded(client.ip, key)
    return user_id, _rehashed(engine, user_id, password, stored)


def _login_failed(throttle: Throttle, client: Client, key: str, reason: str, user: str) -> NoReturn:
    throttle.failed(client.ip, key)
    log.warning("login failed reason=%s user=%s ip=%s", reason, user, client.ip)
    raise LoginFailedError


def _rehashed(engine: Engine, user_id: int, password: str, stored: str) -> str:
    """stored, or a stronger hash of password written in its place."""
    if not passwords.needs_rehash(stored):
        return stored
    fresh = passwords.hash_password(password)
    with write(engine) as connection:
        result = connection.execute(
            update(AppUser)
            .where(AppUser.id == user_id, AppUser.password_hash == stored)
            .values(password_hash=fresh)
        )
    if result.rowcount != 1:
        return stored
    log.info("password rehashed with stronger parameters user_id=%d", user_id)
    return fresh


def login(
    engine: Engine,
    throttle: Throttle,
    username: str,
    password: str,
    *,
    remember: bool,
    client: Client,
) -> str:
    """Check the login and start a new session; returns its secret."""
    user_id, verified = check_login(engine, throttle, username, password, client)
    secret = credentials.issue_session(
        engine,
        user_id,
        verified,
        remember=remember,
        ip=client.ip,
        user_agent=client.user_agent,
    )
    if secret is None:
        # The password changed between the check and the session: the old one no longer counts.
        log.warning("login failed reason=password_changed user_id=%d ip=%s", user_id, client.ip)
        raise LoginFailedError
    log.info("login ok user_id=%d remember=%s ip=%s", user_id, remember, client.ip)
    return secret


def confirm_password(
    engine: Engine,
    throttle: Throttle,
    caller: credentials.Caller,
    current: str,
    client: Client,
) -> str:
    """The caller's stored hash when current is the account's password; throttled like a login.

    CurrentPasswordError otherwise.
    """
    key = username_key(caller.username)
    throttle.check(client.ip, key)
    with engine.connect() as connection:
        stored = connection.execute(
            select(AppUser.password_hash).where(AppUser.id == caller.user_id)
        ).scalar()
    if not isinstance(stored, str) or passwords.check_password(current, stored) != Check.MATCH:
        throttle.failed(client.ip, key)
        log.warning("password confirmation refused user_id=%d ip=%s", caller.user_id, client.ip)
        raise CurrentPasswordError
    throttle.succeeded(client.ip, key)
    return stored


def create_api_token(
    engine: Engine,
    throttle: Throttle,
    caller: credentials.Caller,
    token: credentials.TokenRequest,
    current_password: str | None,
    client: Client,
) -> tuple[str, dict[str, Any]]:
    """A new API token for the caller; an admin-scope one needs the current password."""
    if token.scope is Scope.ADMIN:
        if current_password is None:
            raise ForbiddenError("an admin token needs current_password")
        confirm_password(engine, throttle, caller, current_password, client)
    return credentials.create_token(engine, caller.user_id, token, via="api")


def change_password(
    engine: Engine,
    throttle: Throttle,
    caller: credentials.Caller,
    current: str,
    new: str,
    client: Client,
) -> tuple[str, bool]:
    """Change the caller's password; every session of the account ends and the caller's is
    replaced by a new one, whose secret and remember-me choice are returned.
    """
    stored = confirm_password(engine, throttle, caller, current, client)
    fresh = passwords.hash_password(passwords.checked_password(new, caller.username))
    stamp = as_text(credentials.now())
    with write(engine) as connection:
        remember = connection.execute(
            select(AppToken.remember).where(AppToken.id == caller.credential_id)
        ).scalar()
        changed = connection.execute(
            update(AppUser)
            .where(AppUser.id == caller.user_id, AppUser.password_hash == stored)
            .values(password_hash=fresh, password_changed_at=stamp, updated_at=stamp)
        ).rowcount
        if changed != 1:
            raise CurrentPasswordError
        ended = credentials.end_all_sessions(connection, caller.user_id)
        secret = credentials.insert_session(
            connection,
            caller.user_id,
            remember=bool(remember),
            ip=client.ip,
            user_agent=client.user_agent,
        )
    # Without verified_hash the insert is unconditional, so it always writes its row.
    assert secret is not None
    log.info("password changed user_id=%d sessions_ended=%d", caller.user_id, ended)
    return secret, bool(remember)


def reset_password(engine: Engine, password: str, *, revoke_tokens: bool) -> tuple[int, int]:
    """Set the one account's password from the command line; ends all of its sessions and,
    when asked, revokes its API tokens. Returns how many sessions ended and tokens were revoked.
    """
    user_id, username = the_account(engine)
    fresh = passwords.hash_password(passwords.checked_password(password, username))
    stamp = as_text(credentials.now())
    with write(engine) as connection:
        connection.execute(
            update(AppUser)
            .where(AppUser.id == user_id)
            .values(password_hash=fresh, password_changed_at=stamp, updated_at=stamp)
        )
        ended = credentials.end_all_sessions(connection, user_id)
        revoked = credentials.revoke_all_tokens(connection, user_id) if revoke_tokens else 0
    log.info(
        "password reset user_id=%d sessions_ended=%d tokens_revoked=%d via=cli",
        user_id,
        ended,
        revoked,
    )
    return ended, revoked
