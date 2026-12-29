"""Two-factor sign-in: the authenticator code or a recovery code that follows the password.

Two-factor is on exactly when app_user.totp_secret is set, and a code never works twice. After
LOCK_AFTER wrong codes in a row, authenticator codes stop working until two-factor is turned off
with a recovery code or from the command line.
"""

# Standard library
import base64
import logging
import re
import secrets
import time
from dataclasses import dataclass
from typing import Any

# Third party
from sqlalchemy import (
    ColumnElement,
    Connection,
    Engine,
    delete,
    exists,
    func,
    insert,
    or_,
    select,
    update,
)

# Internal
from app.core.logging import budgeted
from app.db.app_models import AppRecoveryCode, AppUser
from app.db.session import write
from app.services.auth import credentials, totp
from app.services.auth.errors import CODE_MISSING, TwoFactorStateError

log = logging.getLogger("app.auth")

# One budget for the refused password and code warnings.
REFUSED_SIGN_IN = "refused sign-in"

LOCK_AFTER = 100
RECOVERY_CODE_COUNT = 10
RECOVERY_CODE_BYTES = 16
_RECOVERY = re.compile(r"[A-Z2-7]{26}")
FACTOR_COLUMNS = (
    AppUser.id,
    AppUser.password_hash,
    AppUser.totp_secret,
    AppUser.totp_pending_secret,
    AppUser.totp_failures,
)
WRONG = "wrong two-factor code"
REPLAYED = "that code was already used; wait for the next one"
LOCKED = (
    f"authenticator codes are locked after {LOCK_AFTER} wrong codes in a row; "
    "use a recovery code to turn two-factor off, then set it up again"
)
UNREADABLE = "the stored two-factor secret cannot be read; use a recovery code"


def wall_clock() -> float:
    """Unix seconds; authenticator apps count from the epoch, so never a monotonic clock."""
    return time.time()


@dataclass(frozen=True)
class Factor:
    """An account's password hash and two-factor state, read together so a later write can
    check they are unchanged.
    """

    user_id: int
    password_hash: str
    secret: str | None
    pending: str | None
    failures: int

    def unchanged(self) -> tuple[ColumnElement[bool], ...]:
        return credentials.unchanged(self.user_id, self.password_hash, self.secret)

    @property
    def locked(self) -> bool:
        return self.failures >= LOCK_AFTER

    @classmethod
    def from_row(cls, row: Any) -> "Factor":
        user_id, password_hash, secret, pending, failures = row
        # Read back untrusted: a run of failures that is not a number counts as locked.
        if not isinstance(failures, int) or isinstance(failures, bool):
            failures = LOCK_AFTER
        return cls(user_id, password_hash, secret, pending, failures)


@dataclass(frozen=True)
class Proof:
    """What a right code lets a write use up: an authenticator step or a recovery code."""

    step: int | None = None
    recovery_hash: str | None = None

    @property
    def kind(self) -> str:
        return "totp" if self.step is not None else "recovery"


class Refused(Exception):
    """A code that does not pass; reason is the word logged, message what the caller is told."""

    def __init__(self, reason: str, message: str, *, counts: bool = True) -> None:
        super().__init__(message)
        self.reason = reason
        self.counts = counts


def read_factor(engine: Engine, user_id: int) -> Factor | None:
    with engine.connect() as connection:
        row = connection.execute(select(*FACTOR_COLUMNS).where(AppUser.id == user_id)).first()
    return None if row is None else Factor.from_row(row)


def new_recovery_codes() -> list[str]:
    """RECOVERY_CODE_COUNT codes of 128 random bits, 26 base32 letters and digits each."""
    return [
        base64.b32encode(secrets.token_bytes(RECOVERY_CODE_BYTES)).decode("ascii").rstrip("=")
        for _ in range(RECOVERY_CODE_COUNT)
    ]


def recovery_hash(code: str) -> str | None:
    """The stored form of a typed recovery code, or None when it cannot be one.

    Case, spaces and dashes are forgiven so a code can be typed back the way it was grouped.
    """
    typed = totp.typed(code)
    # str.upper alone would also turn some non-ASCII letters into code letters.
    if not typed.isascii():
        return None
    typed = typed.upper()
    return credentials.digest(typed) if _RECOVERY.fullmatch(typed) else None


def proof_for(factor: Factor, code: str | None) -> Proof:
    """The proof this code gives for an account with two-factor on; Refused if none."""
    code = None if code is None else totp.typed(code)
    if not code:
        raise Refused("missing", CODE_MISSING)
    if totp.is_code(code):
        if factor.locked:
            raise Refused("locked", LOCKED)
        key = totp.decode_secret(factor.secret)
        if key is None:
            log.warning(
                "stored two-factor secret unreadable; code refused user_id=%d", factor.user_id
            )
            raise Refused("unreadable_secret", UNREADABLE, counts=False)
        step = totp.matching_step(key, code, wall_clock())
        if step is None:
            raise Refused("wrong_code", WRONG)
        return Proof(step=step)
    hashed = recovery_hash(code)
    if hashed is None:
        raise Refused("wrong_code", WRONG)
    return Proof(recovery_hash=hashed)


def pending_step(factor: Factor, code: str) -> int:
    """The step of a right code from the secret waiting to be confirmed; Refused if none."""
    if factor.secret is not None:
        raise TwoFactorStateError("two-factor is already on")
    key = totp.decode_secret(factor.pending)
    if key is None:
        raise TwoFactorStateError("start the two-factor setup first")
    code = totp.typed(code)
    if not code:
        raise Refused("missing", CODE_MISSING)
    step = totp.matching_step(key, code, wall_clock())
    if step is None:
        raise Refused("wrong_code", WRONG)
    return step


def consume(connection: Connection, factor: Factor, proof: Proof) -> bool:
    """Use the code up inside the caller's transaction; False when it was used already,
    authenticator codes are locked, or the password or secret changed.
    """
    if proof.step is not None:
        return (
            connection.execute(
                update(AppUser)
                .where(
                    *factor.unchanged(),
                    AppUser.totp_failures < LOCK_AFTER,
                    or_(AppUser.totp_last_step.is_(None), AppUser.totp_last_step < proof.step),
                )
                .values(totp_last_step=proof.step, totp_failures=0)
            ).rowcount
            == 1
        )
    used = connection.execute(
        delete(AppRecoveryCode).where(
            AppRecoveryCode.user_id == factor.user_id,
            AppRecoveryCode.code_hash == proof.recovery_hash,
            exists().where(*factor.unchanged()),
        )
    ).rowcount
    if used != 1:
        return False
    # A recovery code ends a run of wrong codes, but never lifts the lock: that takes a new setup.
    connection.execute(
        update(AppUser)
        .where(AppUser.id == factor.user_id, AppUser.totp_failures < LOCK_AFTER)
        .values(totp_failures=0)
    )
    return True


def still_on(connection: Connection, factor: Factor) -> bool:
    """Whether two-factor is still on with the secret and password factor saw, read inside the
    caller's write transaction so nothing can change them before that transaction's writes.
    """
    if factor.secret is None:
        return False
    return connection.execute(select(AppUser.id).where(*factor.unchanged())).first() is not None


def consume_now(engine: Engine, factor: Factor, proof: Proof) -> bool:
    with write(engine) as connection:
        return consume(connection, factor, proof)


def refused(engine: Engine, factor: Factor, refusal: Refused, ip: str) -> None:
    """Log a refused code and, when it counts and two-factor is on, add it to the account's run
    of wrong codes; the run reaching LOCK_AFTER locks authenticator codes.
    """
    failures = None
    if refusal.counts and factor.secret is not None:
        with write(engine) as connection:
            # None when two-factor was turned off meanwhile: there is no run to add to.
            failures = connection.execute(
                update(AppUser)
                .where(AppUser.id == factor.user_id, AppUser.totp_secret.is_not(None))
                .values(totp_failures=AppUser.totp_failures + 1)
                .returning(AppUser.totp_failures)
            ).scalar()
    budgeted(
        log,
        REFUSED_SIGN_IN,
        "two-factor code refused reason=%s user_id=%d ip=%s failures=%s",
        refusal.reason,
        factor.user_id,
        ip,
        "-" if failures is None else failures,
    )
    if failures == LOCK_AFTER:
        log.warning(
            "authenticator codes locked after %d wrong codes in a row user_id=%d; a recovery "
            "code can turn two-factor off, or run `user reset-password --disable-totp`",
            LOCK_AFTER,
            factor.user_id,
        )


def recovery_codes_left(engine: Engine, user_id: int) -> int:
    with engine.connect() as connection:
        return int(
            connection.execute(
                select(func.count())
                .select_from(AppRecoveryCode)
                .where(AppRecoveryCode.user_id == user_id)
            ).scalar_one()
        )


def state(engine: Engine, user_id: int) -> dict[str, Any]:
    """Whether two-factor is on, waiting for its first code or locked; never the secret."""
    factor = read_factor(engine, user_id)
    enabled = factor is not None and factor.secret is not None
    return {
        "enabled": enabled,
        "pending": factor is not None and not enabled and factor.pending is not None,
        "locked": enabled and factor is not None and factor.locked,
        "recovery_codes_left": recovery_codes_left(engine, user_id),
    }


def start(engine: Engine, user_id: int, username: str) -> tuple[str, str]:
    """A new secret waiting for its first code, replacing any earlier one that waited; the
    secret and its otpauth:// address, shown this once.
    """
    secret = totp.new_secret()
    with write(engine) as connection:
        started = connection.execute(
            update(AppUser)
            .where(AppUser.id == user_id, AppUser.totp_secret.is_(None))
            .values(totp_pending_secret=secret, updated_at=credentials.stamp())
        ).rowcount
    if started != 1:
        raise TwoFactorStateError("two-factor is already on; turn it off to set it up again")
    log.info("two-factor secret issued, waiting for its first code user_id=%d", user_id)
    return secret, totp.otpauth_uri(secret, username)


def activate(connection: Connection, factor: Factor, step: int) -> bool:
    """Turn the waiting secret on inside the caller's transaction, its confirming step used up;
    False when the password or the waiting secret changed meanwhile.
    """
    return (
        connection.execute(
            update(AppUser)
            .where(
                *factor.unchanged(),
                AppUser.totp_pending_secret == factor.pending,
            )
            .values(
                totp_secret=factor.pending,
                totp_pending_secret=None,
                totp_last_step=step,
                totp_failures=0,
                updated_at=credentials.stamp(),
            )
        ).rowcount
        == 1
    )


def replace_recovery_codes(connection: Connection, user_id: int) -> list[str]:
    """A new set of recovery codes inside the caller's transaction, every older one gone."""
    codes = new_recovery_codes()
    stamp = credentials.stamp()
    connection.execute(delete(AppRecoveryCode).where(AppRecoveryCode.user_id == user_id))
    connection.execute(
        insert(AppRecoveryCode),
        [
            {"user_id": user_id, "code_hash": credentials.digest(code), "created_at": stamp}
            for code in codes
        ],
    )
    return codes


def clear(connection: Connection, user_id: int) -> None:
    """Turn two-factor off inside the caller's transaction: secrets, the run of wrong codes and
    every recovery code go.
    """
    connection.execute(
        update(AppUser)
        .where(AppUser.id == user_id)
        .values(
            totp_secret=None,
            totp_pending_secret=None,
            totp_last_step=None,
            totp_failures=0,
            updated_at=credentials.stamp(),
        )
    )
    connection.execute(delete(AppRecoveryCode).where(AppRecoveryCode.user_id == user_id))
