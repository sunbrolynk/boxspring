"""Browser sessions and API tokens: issue, resolve and revoke, all in app_token.

A secret is shown once and only its SHA-256 is stored. Every request reads the database, so a
revocation or a reset from the command line applies on the very next request.
"""

# Standard library
import hashlib
import logging
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

# Third party
from sqlalchemy import (
    ColumnElement,
    Connection,
    CursorResult,
    Engine,
    delete,
    exists,
    false,
    insert,
    literal,
    or_,
    select,
    update,
)

# Internal
from app.db.app_models import AppToken, AppUser, as_text
from app.db.session import write
from app.services.auth.errors import (
    SESSION_ENDED,
    AccountChangedError,
    AuthError,
    RuleError,
    ScopeTooWideError,
)
from app.services.auth.scopes import Scope, role_scope

log = logging.getLogger("app.auth")

Kind = Literal["session", "token"]
SESSION_COOKIE = "boxspring_session"
TOKEN_PREFIX = "bxs_"
# Stored hashes cover the prefix, so refusing this one would break tokens already in users' scripts.
LEGACY_TOKEN_PREFIX = "nha_"
SESSION_IDLE, SESSION_MAX = timedelta(hours=1), timedelta(hours=24)
REMEMBER_IDLE, REMEMBER_MAX = timedelta(days=7), timedelta(days=30)
TOUCH_EVERY = timedelta(minutes=1)
TOKEN_DAYS_DEFAULT, TOKEN_DAYS_MAX = 90, 3650
NAME_MAX = 64
USER_AGENT_MAX = 200
_SECRET = r"[A-Za-z0-9_-]{43}"
_SHAPES: dict[Kind, re.Pattern[str]] = {
    "session": re.compile(_SECRET),
    "token": re.compile(f"(?:{TOKEN_PREFIX}|{LEGACY_TOKEN_PREFIX}){_SECRET}"),
}
_TOKEN_COLUMNS = (
    AppToken.id,
    AppToken.user_id,
    AppToken.name,
    AppToken.scope,
    AppToken.display_prefix,
    AppToken.created_at,
    AppToken.last_used_at,
    AppToken.expires_at,
    AppToken.revoked_at,
)


@dataclass(frozen=True)
class TokenRequest:
    """What a new API token is asked to be."""

    name: str
    scope: Scope
    expires_days: int = TOKEN_DAYS_DEFAULT


@dataclass(frozen=True)
class Caller:
    """Who sent a request: the account, the credential and what it may do."""

    user_id: int
    username: str
    credential_id: int
    kind: Kind
    scope: Scope


def now() -> datetime:
    return datetime.now(UTC)


def stamp() -> str:
    """now() as the text the time columns hold."""
    return as_text(now())


def _parse_time(value: object) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def digest(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8", "surrogatepass")).hexdigest()


def unchanged(
    user_id: int, password_hash: str, totp_secret: str | None
) -> tuple[ColumnElement[bool], ...]:
    """WHERE clauses true while the account still has the password hash and two-factor secret
    (or none) that were verified, so a write after slow checks loses to a change in between.
    """
    return (
        AppUser.id == user_id,
        AppUser.password_hash == password_hash,
        AppUser.totp_secret.is_not_distinct_from(totp_secret),
    )


def lifetimes(remember: bool) -> tuple[timedelta, timedelta]:
    """A session's idle and absolute lifetimes."""
    return (REMEMBER_IDLE, REMEMBER_MAX) if remember else (SESSION_IDLE, SESSION_MAX)


def authenticate(engine: Engine, authorization: str | None, cookie: str | None) -> Caller | None:
    """The caller behind a request's Authorization header or, only without one, its cookie.

    A header that is there but wrong never falls back to the cookie.
    """
    if authorization is not None:
        scheme, _, secret = authorization.partition(" ")
        if scheme.lower() != "bearer":
            return None
        return resolve(engine, secret.strip(), "token")
    if cookie is None:
        return None
    return resolve(engine, cookie, "session")


def resolve(engine: Engine, secret: str, kind: Kind) -> Caller | None:
    """The live credential of this kind whose secret this is, or None; marks it used."""
    if not _SHAPES[kind].fullmatch(secret):
        return None
    query = (
        select(
            AppToken.id,
            AppToken.user_id,
            AppToken.kind,
            AppToken.scope,
            AppToken.last_used_at,
            AppToken.expires_at,
            AppToken.revoked_at,
            AppToken.remember,
            AppUser.role,
            AppUser.username,
        )
        .join(AppUser, AppUser.id == AppToken.user_id)
        .where(AppToken.token_hash == digest(secret))
    )
    with engine.connect() as connection:
        row = connection.execute(query).first()
    if row is None or row.kind != kind or row.revoked_at is not None:
        return None
    # Rows are read back untrusted: an unknown word or an unreadable time denies.
    scope, widest = Scope.parse(row.scope), role_scope(row.role)
    expires, last_used = _parse_time(row.expires_at), _parse_time(row.last_used_at)
    moment = now()
    if scope is None or widest is None or expires is None or expires <= moment:
        return None
    if kind == "session":
        idle, _absolute = lifetimes(bool(row.remember))
        if last_used is None or last_used + idle <= moment:
            return None
    # The same rule as the WHERE below: a credential last used a full minute ago is touched.
    if last_used is None or last_used + TOUCH_EVERY <= moment:
        with write(engine) as connection:
            connection.execute(
                update(AppToken)
                .where(
                    AppToken.id == row.id,
                    or_(
                        AppToken.last_used_at.is_(None),
                        AppToken.last_used_at <= as_text(moment - TOUCH_EVERY),
                    ),
                )
                .values(last_used_at=as_text(moment))
            )
    return Caller(row.user_id, row.username, row.id, kind, min(scope, widest))


def prune_sessions(connection: Connection) -> int:
    """Delete sessions past their absolute or idle lifetime; returns how many."""
    moment = now()
    ended = or_(
        AppToken.expires_at.is_(None),
        AppToken.expires_at <= as_text(moment),
        AppToken.revoked_at.is_not(None),
        AppToken.last_used_at.is_(None),
        (AppToken.remember == false()) & (AppToken.last_used_at <= as_text(moment - SESSION_IDLE)),
        (AppToken.remember != false()) & (AppToken.last_used_at <= as_text(moment - REMEMBER_IDLE)),
    )
    return connection.execute(delete(AppToken).where(AppToken.kind == "session", ended)).rowcount


def _insert_token(
    connection: Connection, values: dict[str, object], condition: ColumnElement[bool] | None
) -> CursorResult[Any]:
    """INSERT ... SELECT the values, written only when condition holds."""
    columns = AppToken.__table__.c
    query = select(*(literal(value, columns[name].type) for name, value in values.items()))
    if condition is not None:
        query = query.where(condition)
    return connection.execute(insert(AppToken).from_select(list(values), query))


def insert_session(
    connection: Connection,
    user_id: int,
    *,
    remember: bool,
    ip: str | None,
    user_agent: str | None,
    verified_hash: str | None = None,
    verified_secret: str | None = None,
) -> str | None:
    """A new session for user_id inside the caller's transaction; returns its secret.

    With verified_hash the row is only written while the account still has that password
    hash and that two-factor secret (none by default), so a password or two-factor change that
    commits first wins; None then means no session.
    """
    secret = secrets.token_urlsafe(32)
    moment = now()
    _idle, absolute = lifetimes(remember)
    condition = None
    if verified_hash is not None:
        condition = exists().where(*unchanged(user_id, verified_hash, verified_secret))
    values: dict[str, object] = {
        "user_id": user_id,
        "kind": "session",
        "name": None,
        "scope": Scope.ADMIN.word,
        "token_hash": digest(secret),
        "display_prefix": None,
        "created_at": as_text(moment),
        "last_used_at": as_text(moment),
        "expires_at": as_text(moment + absolute),
        "revoked_at": None,
        "remember": remember,
        "ip": ip,
        "user_agent": None if user_agent is None else user_agent[:USER_AGENT_MAX],
    }
    result = _insert_token(connection, values, condition)
    return secret if result.rowcount == 1 else None


def issue_session(
    engine: Engine,
    user_id: int,
    verified_hash: str,
    *,
    remember: bool,
    ip: str | None,
    user_agent: str | None,
    verified_secret: str | None = None,
    consume: Callable[[Connection], bool] | None = None,
) -> str | None:
    """Prune ended sessions and start a new one, both in one transaction.

    consume, when given, uses up the two-factor code in that same transaction; when it returns
    False there is no session.
    """
    with write(engine) as connection:
        prune_sessions(connection)
        if consume is not None and not consume(connection):
            return None
        return insert_session(
            connection,
            user_id,
            remember=remember,
            ip=ip,
            user_agent=user_agent,
            verified_hash=verified_hash,
            verified_secret=verified_secret,
        )


def rotate_sessions(
    connection: Connection, caller: Caller, *, ip: str | None, user_agent: str | None
) -> tuple[str, bool, int]:
    """End every session of the caller's account inside the caller's transaction and start one
    in place of the caller's, keeping its remember-me choice.

    Returns the new secret, that choice and how many sessions ended. AuthError, with nothing
    written, when the caller's session ended after the request was let in.
    """
    remember = live_session(connection, caller)
    ended = end_all_sessions(connection, caller.user_id)
    secret = insert_session(
        connection, caller.user_id, remember=remember, ip=ip, user_agent=user_agent
    )
    # Without verified_hash the insert is unconditional, so it always writes its row.
    assert secret is not None
    return secret, remember, ended


def live_session(connection: Connection, caller: Caller) -> bool:
    """The remember-me choice of the caller's own session; AuthError when it has ended since
    the request was let in.
    """
    remember = connection.execute(
        select(AppToken.remember).where(
            AppToken.id == caller.credential_id,
            AppToken.user_id == caller.user_id,
            AppToken.kind == "session",
        )
    ).first()
    if remember is None:
        log.warning("change refused reason=session_ended user_id=%d", caller.user_id)
        raise AuthError(SESSION_ENDED)
    return bool(remember[0])


def list_sessions(engine: Engine, user_id: int, current_id: int) -> list[dict[str, Any]]:
    query = (
        select(
            AppToken.id,
            AppToken.created_at,
            AppToken.last_used_at,
            AppToken.expires_at,
            AppToken.remember,
            AppToken.ip,
            AppToken.user_agent,
        )
        .where(AppToken.user_id == user_id, AppToken.kind == "session")
        .order_by(AppToken.id)
    )
    with engine.connect() as connection:
        rows = connection.execute(query).mappings()
        return [
            {**row, "remember": bool(row["remember"]), "current": row["id"] == current_id}
            for row in rows
        ]


def end_session(engine: Engine, user_id: int, session_id: int, *, reason: str) -> bool:
    """Delete one of user_id's sessions; False when it has no such session."""
    with write(engine) as connection:
        result = connection.execute(
            delete(AppToken).where(
                AppToken.id == session_id,
                AppToken.user_id == user_id,
                AppToken.kind == "session",
            )
        )
    if result.rowcount:
        log.info("session ended reason=%s user_id=%d session_id=%d", reason, user_id, session_id)
    return bool(result.rowcount)


def end_every_session(engine: Engine, user_id: int) -> int:
    """Sign user_id out everywhere, the current session included."""
    with write(engine) as connection:
        ended = end_all_sessions(connection, user_id)
    log.info("sessions ended reason=everywhere user_id=%d count=%d", user_id, ended)
    return ended


def end_all_sessions(connection: Connection, user_id: int) -> int:
    """Delete every session of user_id inside the caller's transaction."""
    return connection.execute(
        delete(AppToken).where(AppToken.user_id == user_id, AppToken.kind == "session")
    ).rowcount


def checked_request(token: TokenRequest) -> TokenRequest:
    """token with its name stripped, when the name and expiry meet the rules; RuleError if not."""
    if not 1 <= token.expires_days <= TOKEN_DAYS_MAX:
        raise RuleError(f"a token expires in 1 to {TOKEN_DAYS_MAX} days")
    return replace(token, name=_checked_name(token.name))


def _checked_name(name: str) -> str:
    stripped = name.strip()
    if not 1 <= len(stripped) <= NAME_MAX or not stripped.isprintable():
        raise RuleError(f"a token name is 1 to {NAME_MAX} printable characters")
    return stripped


def create_token(
    engine: Engine,
    user_id: int,
    token: TokenRequest,
    *,
    via: str,
    verified: tuple[ColumnElement[bool], ...] = (),
    session: Caller | None = None,
) -> tuple[str, dict[str, Any]]:
    """A new API token for user_id, no wider than the account's role; the secret and its row.

    verified, the unchanged() clauses of a re-authentication, must still hold when the token
    is written; AccountChangedError otherwise. session, when given, must still be live then;
    AuthError otherwise.
    """
    token = checked_request(token)
    name, scope, expires_days = token.name, token.scope, token.expires_days
    secret = TOKEN_PREFIX + secrets.token_urlsafe(32)
    moment = now()
    with write(engine) as connection:
        role = connection.execute(select(AppUser.role).where(AppUser.id == user_id)).scalar()
        widest = role_scope(role)
        if widest is None or scope > widest:
            raise ScopeTooWideError(widest or Scope.READ)
        if verified and connection.execute(select(AppUser.id).where(*verified)).first() is None:
            raise AccountChangedError
        if session is not None:
            live_session(connection, session)
        # The row comes back from the insert itself, so nothing is read after the commit.
        inserted = connection.execute(
            insert(AppToken)
            .values(
                user_id=user_id,
                kind="token",
                name=name,
                scope=scope.word,
                token_hash=digest(secret),
                display_prefix=secret[: len(TOKEN_PREFIX) + 8],
                created_at=as_text(moment),
                last_used_at=None,
                expires_at=as_text(moment + timedelta(days=expires_days)),
                revoked_at=None,
                remember=False,
                ip=None,
                user_agent=None,
            )
            .returning(*_TOKEN_COLUMNS)
        )
        row = dict(inserted.mappings().one())
    token_id = row["id"]
    log.info(
        "token created token_id=%d name=%s scope=%s user_id=%d via=%s",
        token_id,
        name,
        scope.word,
        user_id,
        via,
    )
    return secret, row


def list_tokens(engine: Engine, user_id: int | None = None) -> list[dict[str, Any]]:
    """API tokens, revoked ones included; every account's when user_id is None."""
    query = select(*_TOKEN_COLUMNS).where(AppToken.kind == "token").order_by(AppToken.id)
    if user_id is not None:
        query = query.where(AppToken.user_id == user_id)
    with engine.connect() as connection:
        return [dict(row) for row in connection.execute(query).mappings()]


def revoke_token(engine: Engine, token_id: int, user_id: int | None = None, *, via: str) -> bool:
    """Mark a live token revoked; False when there is no such live token (for user_id)."""
    statement = (
        update(AppToken)
        .where(AppToken.id == token_id, AppToken.kind == "token", AppToken.revoked_at.is_(None))
        .values(revoked_at=stamp())
    )
    if user_id is not None:
        statement = statement.where(AppToken.user_id == user_id)
    with write(engine) as connection:
        result = connection.execute(statement)
    if result.rowcount:
        log.info("token revoked token_id=%d via=%s", token_id, via)
    return bool(result.rowcount)


def revoke_all_tokens(connection: Connection, user_id: int) -> int:
    """Revoke every live token of user_id inside the caller's transaction."""
    return connection.execute(
        update(AppToken)
        .where(
            AppToken.user_id == user_id,
            AppToken.kind == "token",
            AppToken.revoked_at.is_(None),
        )
        .values(revoked_at=stamp())
    ).rowcount
