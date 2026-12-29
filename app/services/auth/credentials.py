"""Browser sessions and API tokens: issue, resolve and revoke, all in app_token.

A secret is shown once and only its SHA-256 is stored. Every request reads the database, so a
revocation or a reset from the command line applies on the very next request.
"""

# Standard library
import hashlib
import logging
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

# Third party
from sqlalchemy import Connection, Engine, text

# Internal
from app.db.session import write
from app.services.auth.errors import RuleError, ScopeTooWideError
from app.services.auth.scopes import Scope, role_scope

log = logging.getLogger("app.auth")

Kind = Literal["session", "token"]
SESSION_COOKIE = "nha_session"
TOKEN_PREFIX = "nha_"
SESSION_IDLE, SESSION_MAX = timedelta(hours=1), timedelta(hours=24)
REMEMBER_IDLE, REMEMBER_MAX = timedelta(days=7), timedelta(days=30)
TOUCH_EVERY = timedelta(minutes=1)
TOKEN_DAYS_DEFAULT, TOKEN_DAYS_MAX = 90, 3650
NAME_MAX = 64
USER_AGENT_MAX = 200
_SECRET = r"[A-Za-z0-9_-]{43}"
_SHAPES: dict[Kind, re.Pattern[str]] = {
    "session": re.compile(_SECRET),
    "token": re.compile(TOKEN_PREFIX + _SECRET),
}
_ROW = (
    "SELECT t.id, t.user_id, t.kind, t.scope, t.created_at, t.last_used_at, t.expires_at, "
    "t.revoked_at, t.remember, u.role, u.username "
    "FROM app_token t JOIN app_user u ON u.id = t.user_id WHERE t.token_hash = :hash"
)
_INSERT = (
    "INSERT INTO app_token (user_id, kind, name, scope, token_hash, display_prefix, created_at, "
    "last_used_at, expires_at, revoked_at, remember, ip, user_agent) "
    "SELECT :user_id, :kind, :name, :scope, :hash, :prefix, :now, :last_used, :expires, NULL, "
    ":remember, :ip, :user_agent"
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


def as_text(moment: datetime) -> str:
    """The form utc_now() writes, so stored times compare as text."""
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def _parse_time(value: object) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _digest(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8", "surrogatepass")).hexdigest()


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
    with engine.connect() as connection:
        row = connection.execute(text(_ROW), {"hash": _digest(secret)}).mappings().first()
    if row is None or row["kind"] != kind or row["revoked_at"] is not None:
        return None
    # Rows are read back untrusted: an unknown word or an unreadable time denies.
    scope, widest = Scope.parse(row["scope"]), role_scope(row["role"])
    expires, last_used = _parse_time(row["expires_at"]), _parse_time(row["last_used_at"])
    moment = now()
    if scope is None or widest is None or expires is None or expires <= moment:
        return None
    if kind == "session":
        idle, _absolute = lifetimes(bool(row["remember"]))
        if last_used is None or last_used + idle <= moment:
            return None
    if last_used is None or last_used + TOUCH_EVERY <= moment:
        with write(engine) as connection:
            connection.execute(
                text(
                    "UPDATE app_token SET last_used_at = :now WHERE id = :id "
                    "AND (last_used_at IS NULL OR last_used_at < :cutoff)"
                ),
                {"now": as_text(moment), "id": row["id"], "cutoff": as_text(moment - TOUCH_EVERY)},
            )
    return Caller(row["user_id"], row["username"], row["id"], kind, min(scope, widest))


def prune_sessions(connection: Connection) -> int:
    """Delete sessions past their absolute or idle lifetime; returns how many."""
    moment = now()
    result = connection.execute(
        text(
            "DELETE FROM app_token WHERE kind = 'session' AND (expires_at IS NULL "
            "OR expires_at <= :now OR revoked_at IS NOT NULL OR last_used_at IS NULL "
            "OR (remember = 0 AND last_used_at <= :idle) "
            "OR (remember != 0 AND last_used_at <= :remember_idle))"
        ),
        {
            "now": as_text(moment),
            "idle": as_text(moment - SESSION_IDLE),
            "remember_idle": as_text(moment - REMEMBER_IDLE),
        },
    )
    return result.rowcount


def insert_session(
    connection: Connection,
    user_id: int,
    *,
    remember: bool,
    ip: str | None,
    user_agent: str | None,
    verified_hash: str | None = None,
) -> str | None:
    """A new session for user_id inside the caller's transaction; returns its secret.

    With verified_hash the row is only written while the account still has that password
    hash, so a password change that commits first wins; None then means no session.
    """
    secret = secrets.token_urlsafe(32)
    moment = now()
    _idle, absolute = lifetimes(remember)
    statement = _INSERT
    if verified_hash is not None:
        statement += (
            " WHERE EXISTS (SELECT 1 FROM app_user WHERE id = :user_id "
            "AND password_hash = :verified)"
        )
    result = connection.execute(
        text(statement),
        {
            "user_id": user_id,
            "kind": "session",
            "name": None,
            "scope": Scope.ADMIN.word,
            "hash": _digest(secret),
            "prefix": None,
            "now": as_text(moment),
            "last_used": as_text(moment),
            "expires": as_text(moment + absolute),
            "remember": remember,
            "ip": ip,
            "user_agent": None if user_agent is None else user_agent[:USER_AGENT_MAX],
            "verified": verified_hash,
        },
    )
    return secret if result.rowcount == 1 else None


def issue_session(
    engine: Engine,
    user_id: int,
    verified_hash: str,
    *,
    remember: bool,
    ip: str | None,
    user_agent: str | None,
) -> str | None:
    """Prune ended sessions and start a new one, both in one transaction."""
    with write(engine) as connection:
        prune_sessions(connection)
        return insert_session(
            connection,
            user_id,
            remember=remember,
            ip=ip,
            user_agent=user_agent,
            verified_hash=verified_hash,
        )


def list_sessions(engine: Engine, user_id: int, current_id: int) -> list[dict[str, Any]]:
    with engine.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT id, created_at, last_used_at, expires_at, remember, ip, user_agent "
                "FROM app_token "
                "WHERE user_id = :user_id AND kind = 'session' ORDER BY id"
            ),
            {"user_id": user_id},
        ).mappings()
        return [
            {**row, "remember": bool(row["remember"]), "current": row["id"] == current_id}
            for row in rows
        ]


def end_session(engine: Engine, user_id: int, session_id: int, *, reason: str) -> bool:
    """Delete one of user_id's sessions; False when it has no such session."""
    with write(engine) as connection:
        result = connection.execute(
            text(
                "DELETE FROM app_token WHERE id = :id AND user_id = :user_id AND kind = 'session'"
            ),
            {"id": session_id, "user_id": user_id},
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
        text("DELETE FROM app_token WHERE user_id = :user_id AND kind = 'session'"),
        {"user_id": user_id},
    ).rowcount


def _checked_name(name: str) -> str:
    stripped = name.strip()
    if not 1 <= len(stripped) <= NAME_MAX or not stripped.isprintable():
        raise RuleError(f"a token name is 1 to {NAME_MAX} printable characters")
    return stripped


def create_token(
    engine: Engine, user_id: int, token: TokenRequest, *, via: str
) -> tuple[str, dict[str, Any]]:
    """A new API token for user_id, no wider than the account's role; the secret and its row."""
    name, scope, expires_days = _checked_name(token.name), token.scope, token.expires_days
    if not 1 <= expires_days <= TOKEN_DAYS_MAX:
        raise RuleError(f"a token expires in 1 to {TOKEN_DAYS_MAX} days")
    secret = TOKEN_PREFIX + secrets.token_urlsafe(32)
    moment = now()
    with write(engine) as connection:
        role = connection.execute(
            text("SELECT role FROM app_user WHERE id = :id"), {"id": user_id}
        ).scalar()
        widest = role_scope(role)
        if widest is None or scope > widest:
            raise ScopeTooWideError(widest or Scope.READ)
        result = connection.execute(
            text(_INSERT),
            {
                "user_id": user_id,
                "kind": "token",
                "name": name,
                "scope": scope.word,
                "hash": _digest(secret),
                "prefix": secret[: len(TOKEN_PREFIX) + 8],
                "now": as_text(moment),
                "last_used": None,
                "expires": as_text(moment + timedelta(days=expires_days)),
                "remember": False,
                "ip": None,
                "user_agent": None,
            },
        )
        token_id = result.lastrowid
    log.info(
        "token created token_id=%d name=%s scope=%s user_id=%d via=%s",
        token_id,
        name,
        scope.word,
        user_id,
        via,
    )
    [row] = [token for token in list_tokens(engine) if token["id"] == token_id]
    return secret, row


def list_tokens(engine: Engine, user_id: int | None = None) -> list[dict[str, Any]]:
    """API tokens, revoked ones included; every account's when user_id is None."""
    with engine.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT id, user_id, name, scope, display_prefix, created_at, last_used_at, "
                "expires_at, revoked_at FROM app_token WHERE kind = 'token' "
                "AND (:user_id IS NULL OR user_id = :user_id) ORDER BY id"
            ),
            {"user_id": user_id},
        ).mappings()
        return [dict(row) for row in rows]


def revoke_token(engine: Engine, token_id: int, user_id: int | None = None, *, via: str) -> bool:
    """Mark a live token revoked; False when there is no such live token (for user_id)."""
    with write(engine) as connection:
        result = connection.execute(
            text(
                "UPDATE app_token SET revoked_at = :now WHERE id = :id AND kind = 'token' "
                "AND revoked_at IS NULL AND (:user_id IS NULL OR user_id = :user_id)"
            ),
            {"now": as_text(now()), "id": token_id, "user_id": user_id},
        )
    if result.rowcount:
        log.info("token revoked token_id=%d via=%s", token_id, via)
    return bool(result.rowcount)


def revoke_all_tokens(connection: Connection, user_id: int) -> int:
    """Revoke every live token of user_id inside the caller's transaction."""
    return connection.execute(
        text(
            "UPDATE app_token SET revoked_at = :now WHERE user_id = :user_id "
            "AND kind = 'token' AND revoked_at IS NULL"
        ),
        {"now": as_text(now()), "user_id": user_id},
    ).rowcount
