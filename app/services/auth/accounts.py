"""The account: create it, check a login with its two-factor code, change or reset its
password, create API tokens, and turn two-factor on and off.

Hashing always happens before any transaction opens, so a slow scrypt never holds the write
lock. A login costs exactly one scrypt whether or not the username exists.
"""

# Standard library
import logging
import unicodedata
from dataclasses import dataclass
from functools import partial
from typing import Any, NoReturn

# Third party
from sqlalchemy import Connection, Engine, exists, insert, literal, select, update
from sqlalchemy.exc import SQLAlchemyError

# Internal
from app.core.logging import budgeted, log_failure
from app.db.app_models import AppUser
from app.db.session import write
from app.services.auth import credentials, passwords, second_factor
from app.services.auth.errors import (
    AccountChangedError,
    AccountExistsError,
    BusyError,
    ChangeCodeError,
    CodeRefusedError,
    CodeRequiredError,
    CurrentPasswordError,
    ForbiddenError,
    LoginFailedError,
    NoAccountError,
    RuleError,
    TwoFactorStateError,
)
from app.services.auth.passwords import Check
from app.services.auth.scopes import Scope
from app.services.auth.throttle import Throttle

log = logging.getLogger("app.auth")

USERNAME_MAX = 64
CHANGED_MEANWHILE = "two-factor changed meanwhile; nothing was changed, try again"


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
    stamp = credentials.stamp()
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
) -> second_factor.Factor:
    """The account's password hash and two-factor state when the password is right.

    Throttled before any hashing; LoginFailedError, the same for an unknown username and a
    wrong password, otherwise. The throttle is cleared, and a hash with weaker parameters
    replaced, by the caller once the whole sign-in has passed.
    """
    key = username_key(username)
    throttle.check(client.ip, key)
    row = None
    # No account has such a name, and SQLite could not even take it as a parameter.
    if not passwords.has_refused_characters(key):
        with engine.connect() as connection:
            row = connection.execute(
                select(AppUser.username, *second_factor.FACTOR_COLUMNS).where(
                    AppUser.username_key == key
                )
            ).first()
    if row is None:
        passwords.check_password(password, passwords.dummy_hash())
        _login_failed(throttle, client, key, "unknown_user", "unknown")
    name, factor = row[0], second_factor.Factor.from_row(row[1:])
    found = passwords.check_password(password, factor.password_hash)
    if found is Check.UNREADABLE:
        log.warning("stored password hash unreadable; login refused user_id=%d", factor.user_id)
        _login_failed(throttle, client, key, "unreadable_hash", name)
    if found is not Check.MATCH:
        _login_failed(throttle, client, key, "wrong_password", name)
    return factor


def _login_failed(throttle: Throttle, client: Client, key: str, reason: str, user: str) -> NoReturn:
    throttle.failed(client.ip, key)
    budgeted(
        log,
        second_factor.REFUSED_SIGN_IN,
        "login failed reason=%s user=%s ip=%s",
        reason,
        user,
        client.ip,
    )
    raise LoginFailedError


def _rehashed(engine: Engine, user_id: int, password: str, stored: str) -> None:
    """Write a stronger hash of password in place of stored when stored is weaker.

    Runs after the sign-in committed, so a failure here is logged and never fails the sign-in.
    """
    if not passwords.needs_rehash(stored):
        return
    try:
        fresh = passwords.hash_password(password)
        with write(engine) as connection:
            result = connection.execute(
                update(AppUser)
                .where(AppUser.id == user_id, AppUser.password_hash == stored)
                .values(password_hash=fresh)
            )
    except (BusyError, SQLAlchemyError) as error:
        log_failure(log, "password rehash skipped", error, level=logging.WARNING, user_id=user_id)
        return
    if result.rowcount == 1:
        log.info("password rehashed with stronger parameters user_id=%d", user_id)


def _code_refused(
    engine: Engine,
    throttle: Throttle,
    client: Client,
    key: str,
    factor: second_factor.Factor,
    refusal: second_factor.Refused,
    *,
    at_login: bool,
) -> NoReturn:
    """Count a refused two-factor code everywhere a wrong password counts, then refuse.

    A code refused for the server's own fault, an unreadable stored secret, counts nowhere.
    """
    if refusal.counts:
        throttle.failed(client.ip, key)
    second_factor.refused(engine, factor, refusal, client.ip)
    if not at_login:
        raise ChangeCodeError(
            str(refusal), CodeRequiredError.code if refusal.reason == "missing" else None
        )
    if refusal.reason == "missing":
        raise CodeRequiredError
    raise CodeRefusedError(str(refusal))


def _proof(
    engine: Engine,
    throttle: Throttle,
    client: Client,
    key: str,
    factor: second_factor.Factor,
    code: str | None,
    *,
    at_login: bool,
) -> second_factor.Proof:
    try:
        return second_factor.proof_for(factor, code)
    except second_factor.Refused as refusal:
        _code_refused(engine, throttle, client, key, factor, refusal, at_login=at_login)


def _refuse_unless_changed(
    engine: Engine,
    throttle: Throttle,
    client: Client,
    key: str,
    factor: second_factor.Factor,
    proof: second_factor.Proof,
    *,
    at_login: bool,
) -> None:
    """Refuse a code the write could not use up, counted as a used step, locked codes or an
    unknown recovery code; returns, counting nothing, when the account changed meanwhile.
    """
    fresh = second_factor.read_factor(engine, factor.user_id)
    if fresh is None or (fresh.password_hash, fresh.secret) != (
        factor.password_hash,
        factor.secret,
    ):
        return
    if proof.step is None:
        refusal = second_factor.Refused("wrong_code", second_factor.WRONG)
    elif fresh.locked:
        refusal = second_factor.Refused("locked", second_factor.LOCKED)
    else:
        refusal = second_factor.Refused("replayed", second_factor.REPLAYED)
    _code_refused(engine, throttle, client, key, factor, refusal, at_login=at_login)


def _proof_used(engine: Engine, factor: second_factor.Factor, proof: second_factor.Proof) -> None:
    if proof.recovery_hash is None:
        return
    # The code is already used up, so a failed count must not fail what it allowed.
    try:
        left = second_factor.recovery_codes_left(engine, factor.user_id)
    except SQLAlchemyError as error:
        log_failure(
            log,
            "recovery code used",
            error,
            level=logging.WARNING,
            user_id=factor.user_id,
            left="unknown",
        )
        return
    log.info("recovery code used user_id=%d left=%d", factor.user_id, left)


def login(
    engine: Engine,
    throttle: Throttle,
    username: str,
    password: str,
    code: str | None = None,
    *,
    remember: bool,
    client: Client,
) -> str:
    """Check the password, then the two-factor code when the account has it on, and start a
    new session with the code used up in the same transaction; returns the session's secret.
    """
    factor = check_login(engine, throttle, username, password, client)
    key = username_key(username)
    proof = None
    if factor.secret is not None:
        proof = _proof(engine, throttle, client, key, factor, code, at_login=True)
    secret = credentials.issue_session(
        engine,
        factor.user_id,
        factor.password_hash,
        remember=remember,
        ip=client.ip,
        user_agent=client.user_agent,
        verified_secret=factor.secret,
        consume=None
        if proof is None
        else partial(second_factor.consume, factor=factor, proof=proof),
    )
    if secret is None and proof is not None:
        _refuse_unless_changed(engine, throttle, client, key, factor, proof, at_login=True)
    if secret is None:
        # The password or two-factor changed between the check and the session.
        budgeted(
            log,
            second_factor.REFUSED_SIGN_IN,
            "login failed reason=credentials_changed user_id=%d ip=%s",
            factor.user_id,
            client.ip,
        )
        raise LoginFailedError
    throttle.succeeded(client.ip, key)
    _rehashed(engine, factor.user_id, password, factor.password_hash)
    if proof is not None:
        _proof_used(engine, factor, proof)
    log.info(
        "login ok user_id=%d remember=%s second_factor=%s ip=%s",
        factor.user_id,
        remember,
        "none" if proof is None else proof.kind,
        client.ip,
    )
    return secret


def _checked_password(
    engine: Engine, throttle: Throttle, caller: credentials.Caller, current: str, client: Client
) -> second_factor.Factor:
    """The caller's account when current is its password; CurrentPasswordError otherwise.

    Throttled like a login; the throttle is cleared by the caller once everything passed.
    """
    throttle.check(client.ip, username_key(caller.username))
    factor = second_factor.read_factor(engine, caller.user_id)
    if (
        factor is None
        or not isinstance(factor.password_hash, str)
        or passwords.check_password(current, factor.password_hash) != Check.MATCH
    ):
        throttle.failed(client.ip, username_key(caller.username))
        budgeted(
            log,
            second_factor.REFUSED_SIGN_IN,
            "password confirmation refused user_id=%d ip=%s",
            caller.user_id,
            client.ip,
        )
        raise CurrentPasswordError
    return factor


def reauthenticate(
    engine: Engine,
    throttle: Throttle,
    caller: credentials.Caller,
    current: str,
    code: str | None,
    client: Client,
) -> second_factor.Factor:
    """The caller's account when current is its password and, with two-factor on, code is a
    right code, which is used up; throttled like a login.

    CurrentPasswordError, ChangeCodeError or AccountChangedError otherwise; AuthError, with
    the code kept, when the caller's session ended meanwhile.
    """
    key = username_key(caller.username)
    factor = _checked_password(engine, throttle, caller, current, client)
    with engine.connect() as connection:
        credentials.live_session(connection, caller)
    if factor.secret is not None:
        proof = _proof(engine, throttle, client, key, factor, code, at_login=False)
        # Used up before the change commits, so no change has to carry the proof; a change
        # that then loses a race costs this code.
        if not second_factor.consume_now(engine, factor, proof):
            _refuse_unless_changed(engine, throttle, client, key, factor, proof, at_login=False)
            _changed_meanwhile("reauthenticate", caller.user_id, AccountChangedError())
        _proof_used(engine, factor, proof)
    throttle.succeeded(client.ip, key)
    return factor


def create_api_token(
    engine: Engine,
    throttle: Throttle,
    caller: credentials.Caller,
    token: credentials.TokenRequest,
    current_password: str | None,
    client: Client,
    code: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """A new API token for the caller; an admin-scope one needs the current password, and the
    two-factor code when that is on.
    """
    # Checked first so a refused name or expiry never uses up the two-factor code.
    token = credentials.checked_request(token)
    if token.scope is Scope.ADMIN:
        if current_password is None:
            raise ForbiddenError("an admin token needs current_password")
        factor = reauthenticate(engine, throttle, caller, current_password, code, client)
        try:
            return credentials.create_token(
                engine,
                caller.user_id,
                token,
                via="api",
                verified=factor.unchanged(),
                session=caller,
            )
        except AccountChangedError as error:
            _changed_meanwhile("create_admin_token", caller.user_id, error)
    return credentials.create_token(engine, caller.user_id, token, via="api")


def change_password(
    engine: Engine,
    throttle: Throttle,
    caller: credentials.Caller,
    current: str,
    new: str,
    client: Client,
    code: str | None = None,
) -> tuple[str, bool]:
    """Change the caller's password; every session of the account ends and the caller's is
    replaced by a new one, whose secret and remember-me choice are returned.
    """
    # Checked first so a refused new password never uses up the two-factor code.
    new = passwords.checked_password(new, caller.username)
    factor = reauthenticate(engine, throttle, caller, current, code, client)
    fresh = passwords.hash_password(new)
    stamp = credentials.stamp()
    with write(engine) as connection:
        changed = connection.execute(
            update(AppUser)
            .where(*factor.unchanged())
            .values(password_hash=fresh, password_changed_at=stamp, updated_at=stamp)
        ).rowcount
        if changed != 1:
            _changed_meanwhile("change_password", caller.user_id, AccountChangedError())
        secret, remember, ended = _rotate(connection, caller, client)
    log.info("password changed user_id=%d sessions_ended=%d", caller.user_id, ended)
    return secret, remember


def _rotate(
    connection: Connection, caller: credentials.Caller, client: Client
) -> tuple[str, bool, int]:
    return credentials.rotate_sessions(
        connection, caller, ip=client.ip, user_agent=client.user_agent
    )


def _two_factor_on(engine: Engine, caller: credentials.Caller) -> bool:
    factor = second_factor.read_factor(engine, caller.user_id)
    return factor is not None and factor.secret is not None


def _changed_meanwhile(action: str, user_id: int, error: Exception | None = None) -> NoReturn:
    """Log and refuse a change whose checks passed but whose account changed before the write."""
    log.warning("change refused reason=changed_meanwhile action=%s user_id=%d", action, user_id)
    raise error or TwoFactorStateError(CHANGED_MEANWHILE)


def two_factor_state(engine: Engine, caller: credentials.Caller) -> dict[str, Any]:
    return second_factor.state(engine, caller.user_id)


def start_two_factor(engine: Engine, caller: credentials.Caller) -> tuple[str, str]:
    """A secret for the caller's authenticator app, waiting for its first code."""
    return second_factor.start(engine, caller.user_id, caller.username)


def confirm_two_factor(
    engine: Engine,
    throttle: Throttle,
    caller: credentials.Caller,
    current: str,
    code: str,
    client: Client,
) -> tuple[list[str], str, bool]:
    """Turn two-factor on with the first right code from the waiting secret; every session
    ends and the caller's is replaced. Returns the recovery codes, shown this once, the new
    session's secret and its remember-me choice.
    """
    key = username_key(caller.username)
    factor = _checked_password(engine, throttle, caller, current, client)
    try:
        step = second_factor.pending_step(factor, code)
    except second_factor.Refused as refusal:
        _code_refused(engine, throttle, client, key, factor, refusal, at_login=False)
    with write(engine) as connection:
        if not second_factor.activate(connection, factor, step):
            _changed_meanwhile(
                "turn_on",
                caller.user_id,
                TwoFactorStateError("the password or the two-factor setup changed; start again"),
            )
        codes = second_factor.replace_recovery_codes(connection, caller.user_id)
        secret, remember, ended = _rotate(connection, caller, client)
    throttle.succeeded(client.ip, key)
    log.info("two-factor turned on user_id=%d sessions_ended=%d", caller.user_id, ended)
    return codes, secret, remember


def disable_two_factor(
    engine: Engine,
    throttle: Throttle,
    caller: credentials.Caller,
    current: str,
    code: str,
    client: Client,
) -> tuple[str, bool]:
    """Turn two-factor off with the password and a code (a recovery code works while
    authenticator codes are locked); every session ends and the caller's is replaced.
    """
    if not _two_factor_on(engine, caller):
        raise TwoFactorStateError("two-factor is already off")
    factor = reauthenticate(engine, throttle, caller, current, code, client)
    with write(engine) as connection:
        if not second_factor.still_on(connection, factor):
            _changed_meanwhile("turn_off", caller.user_id)
        second_factor.clear(connection, caller.user_id)
        secret, remember, ended = _rotate(connection, caller, client)
    log.info("two-factor turned off user_id=%d sessions_ended=%d via=api", caller.user_id, ended)
    return secret, remember


def replace_recovery_codes(
    engine: Engine,
    throttle: Throttle,
    caller: credentials.Caller,
    current: str,
    code: str,
    client: Client,
) -> tuple[list[str], str, bool]:
    """A new set of recovery codes, every older one gone; every session ends and the caller's
    is replaced. Returns the codes, shown this once, and the new session.
    """
    if not _two_factor_on(engine, caller):
        raise TwoFactorStateError("turn two-factor on first")
    factor = reauthenticate(engine, throttle, caller, current, code, client)
    with write(engine) as connection:
        if not second_factor.still_on(connection, factor):
            _changed_meanwhile("replace_recovery_codes", caller.user_id)
        codes = second_factor.replace_recovery_codes(connection, caller.user_id)
        secret, remember, ended = _rotate(connection, caller, client)
    log.info("recovery codes replaced user_id=%d sessions_ended=%d", caller.user_id, ended)
    return codes, secret, remember


def reset_password(
    engine: Engine, password: str, *, revoke_tokens: bool, disable_totp: bool = False
) -> tuple[int, int]:
    """Set the one account's password from the command line; ends all of its sessions and,
    when asked, revokes its API tokens and turns two-factor off, the only way to do that
    without a code. Returns how many sessions ended and tokens were revoked.
    """
    user_id, username = the_account(engine)
    fresh = passwords.hash_password(passwords.checked_password(password, username))
    stamp = credentials.stamp()
    with write(engine) as connection:
        connection.execute(
            update(AppUser)
            .where(AppUser.id == user_id)
            .values(password_hash=fresh, password_changed_at=stamp, updated_at=stamp)
        )
        ended = credentials.end_all_sessions(connection, user_id)
        revoked = credentials.revoke_all_tokens(connection, user_id) if revoke_tokens else 0
        if disable_totp:
            second_factor.clear(connection, user_id)
    log.info(
        "password reset user_id=%d sessions_ended=%d tokens_revoked=%d two_factor_off=%s via=cli",
        user_id,
        ended,
        revoked,
        disable_totp,
    )
    if disable_totp:
        log.warning("two-factor turned off user_id=%d via=cli", user_id)
    return ended, revoked
