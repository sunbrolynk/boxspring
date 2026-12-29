"""The first account: a one-time code in a file only the owner can read, claimed once over the API.

While no account exists, every start writes a new code to setup-code.txt beside the database
and logs where it is, never what it says. The server keeps only the code's SHA-256.
"""

# Standard library
import hashlib
import hmac
import logging
import os
import secrets
from pathlib import Path

# Third party
from sqlalchemy import Engine

# Internal
from app.core.files import remove_regular
from app.core.logging import budgeted, log_failure
from app.services.auth import accounts, credentials, second_factor
from app.services.auth.errors import AccountExistsError, SetupClosedError, SetupCodeError
from app.services.auth.throttle import Throttle

log = logging.getLogger("app.auth")

SETUP_FILE = "setup-code.txt"
CODE_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"
CODE_LENGTH = 20
# O_NOFOLLOW: a symlink planted where the code goes is refused, never written through.
_OPEN_FLAGS = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)


def setup_path(database_path: Path) -> Path:
    return database_path.parent / SETUP_FILE


def _digest(code: str) -> bytes:
    return hashlib.sha256(code.encode("utf-8", "surrogatepass")).digest()


def write_setup_code(engine: Engine, database_path: Path) -> bytes | None:
    """A fresh code's SHA-256 while no account exists, else None; a stale code file goes.

    Raises OSError, FileExistsError for anything but a regular file in the way.
    """
    path = setup_path(database_path)
    remove_regular(path)
    if accounts.has_account(engine):
        return None
    code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
    descriptor = os.open(path, _OPEN_FLAGS, 0o600)
    with os.fdopen(descriptor, "w", encoding="ascii") as file:
        file.write(code + "\n")
    log.info("setup code written path=%s", path)
    return _digest(code)


def claim(
    engine: Engine,
    digest: bytes | None,
    throttle: Throttle,
    code: str,
    username: str,
    password: str,
    *,
    database_path: Path,
    client: accounts.Client,
) -> str:
    """Create the first account with the setup code and sign it in; returns the session secret.

    SetupClosedError once there is nothing to claim, the losing side of a race included.
    """
    if digest is None:
        raise SetupClosedError("setup is already done")
    throttle.check(client.ip)
    typed = code.strip().upper().replace("-", "").replace(" ", "")
    if not hmac.compare_digest(_digest(typed), digest):
        throttle.failed(client.ip)
        budgeted(
            log,
            second_factor.REFUSED_SIGN_IN,
            "setup claim refused reason=wrong_code ip=%s",
            client.ip,
        )
        raise SetupCodeError("wrong setup code")
    username, password_hash = accounts.new_account(username, password)
    try:
        user_id = accounts.insert_first_account(engine, username, password_hash, via="setup")
    except AccountExistsError:
        raise SetupClosedError("setup is already done") from None
    throttle.succeeded(client.ip)
    secret = credentials.issue_session(
        engine,
        user_id,
        password_hash,
        remember=False,
        ip=client.ip,
        user_agent=client.user_agent,
    )
    try:
        remove_regular(setup_path(database_path))
    except OSError as error:
        # The code can no longer be claimed, so a file left behind is untidy, not a risk.
        log_failure(log, "setup code file not removed", error, level=logging.WARNING)
    log.info("setup code claimed user_id=%d ip=%s", user_id, client.ip)
    if secret is None:
        raise SetupClosedError("setup is already done")
    return secret
