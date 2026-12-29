"""Password hashing with scrypt and the rules a new password must meet.

Every hash and check waits for one of two slots, so a burst of logins cannot take more than
about 64 MiB of memory between them. Stored hashes carry their parameters, so a stronger
setting later rehashes each password at its next login.
"""

# Standard library
import base64
import enum
import functools
import hashlib
import hmac
import re
import secrets
import threading
import unicodedata
from dataclasses import dataclass
from pathlib import Path

# Internal
from app.services.auth.errors import BusyError, PasswordRuleError

N_LOG2, BLOCK_SIZE, PARALLELISM = 15, 8, 3
KEY_BYTES = 32
SALT_BYTES = 16
MAX_MEMORY = 64 * 1024 * 1024
SLOT_WAIT_SECONDS = 5.0
MIN_LENGTH, MAX_LENGTH = 15, 256
APP_WORDS = ("nhentai", "archivist", "boxspring")
BLOCKLIST_PATH = Path(__file__).with_name("common-passwords.txt")
# Bounds on what a stored hash may ask for, so an edited row cannot make every login hang;
# _parse also refuses any that would not fit in MAX_MEMORY.
_HASH = re.compile(
    r"scrypt\$ln=(1[0-9]|20),r=([1-9]|1[0-6]),p=([1-9]|1[0-6])"
    r"\$([A-Za-z0-9+/]{22,88})\$([A-Za-z0-9+/]{43})"
)
_REFUSED_CATEGORIES = ("Cc", "Cs")

_slots = threading.BoundedSemaphore(2)


class Check(enum.Enum):
    MATCH = "match"
    MISMATCH = "mismatch"
    UNREADABLE = "unreadable"


@dataclass(frozen=True)
class _Stored:
    n_log2: int
    block_size: int
    parallelism: int
    salt: bytes
    key: bytes


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.b64decode(text + "=" * (-len(text) % 4), validate=True)


def _derive(password: str, salt: bytes, n_log2: int, block_size: int, parallelism: int) -> bytes:
    if not _slots.acquire(timeout=SLOT_WAIT_SECONDS):
        raise BusyError("the server is busy checking other passwords; try again shortly")
    try:
        # surrogatepass: a lone surrogate from JSON still costs one full hash, never a 500.
        return hashlib.scrypt(
            unicodedata.normalize("NFC", password).encode("utf-8", "surrogatepass"),
            salt=salt,
            n=2**n_log2,
            r=block_size,
            p=parallelism,
            dklen=KEY_BYTES,
            maxmem=MAX_MEMORY,
        )
    finally:
        _slots.release()


def hash_password(password: str) -> str:
    """The password as `scrypt$ln=..,r=..,p=..$<salt>$<key>` with a fresh salt."""
    salt = secrets.token_bytes(SALT_BYTES)
    key = _derive(password, salt, N_LOG2, BLOCK_SIZE, PARALLELISM)
    return f"scrypt$ln={N_LOG2},r={BLOCK_SIZE},p={PARALLELISM}${_b64(salt)}${_b64(key)}"


def _memory(n_log2: int, block_size: int, parallelism: int) -> int:
    """The bytes OpenSSL's scrypt needs for these parameters, as it checks them against maxmem."""
    return 128 * block_size * ((1 << n_log2) + 2 + parallelism)


def _parse(stored: str) -> _Stored | None:
    found = _HASH.fullmatch(stored)
    if found is None:
        return None
    try:
        salt, key = _unb64(found[4]), _unb64(found[5])
    except ValueError:
        return None
    n_log2, block_size, parallelism = int(found[1]), int(found[2]), int(found[3])
    if len(salt) < SALT_BYTES or len(key) != KEY_BYTES:
        return None
    if _memory(n_log2, block_size, parallelism) > MAX_MEMORY:
        return None
    return _Stored(n_log2, block_size, parallelism, salt, key)


@functools.cache
def dummy_hash() -> str:
    """A hash no password matches, checked against for unknown users so they cost the same."""
    return hash_password(secrets.token_urlsafe(32))


def check_password(password: str, stored: str) -> Check:
    """Compare password with stored; always exactly one scrypt, even for an unreadable hash."""
    parsed = _parse(stored)
    if parsed is not None:
        try:
            key = _derive(
                password, parsed.salt, parsed.n_log2, parsed.block_size, parsed.parallelism
            )
        except ValueError:
            # scrypt refused the parameters before doing any work; the fallback below is the
            # one full hash this attempt costs.
            parsed = None
    if parsed is None:
        _derive(password, secrets.token_bytes(SALT_BYTES), N_LOG2, BLOCK_SIZE, PARALLELISM)
        return Check.UNREADABLE
    return Check.MATCH if hmac.compare_digest(key, parsed.key) else Check.MISMATCH


def needs_rehash(stored: str) -> bool:
    """True when stored was made with weaker parameters than the current ones."""
    parsed = _parse(stored)
    return parsed is not None and (
        parsed.n_log2 < N_LOG2 or parsed.block_size < BLOCK_SIZE or parsed.parallelism < PARALLELISM
    )


@functools.cache
def _blocklist() -> frozenset[str]:
    lines = BLOCKLIST_PATH.read_text(encoding="utf-8").splitlines()
    return frozenset(line for line in lines if line and not line.startswith("#"))


def has_refused_characters(text: str) -> bool:
    """Control characters or lone surrogates, refused in passwords and usernames."""
    return any(unicodedata.category(char) in _REFUSED_CATEGORIES for char in text)


def checked_password(password: str, username: str) -> str:
    """The password in NFC when it meets the rules; PasswordRuleError naming the rule if not.

    The error never repeats the password.
    """
    password = unicodedata.normalize("NFC", password)
    folded = password.casefold()
    if len(password) < MIN_LENGTH:
        raise PasswordRuleError(f"the password is too short: use at least {MIN_LENGTH} characters")
    if len(password) > MAX_LENGTH:
        raise PasswordRuleError(f"the password is too long: use at most {MAX_LENGTH} characters")
    if has_refused_characters(password):
        raise PasswordRuleError("the password contains control characters")
    if len(set(password)) == 1:
        raise PasswordRuleError("the password is one character repeated")
    if username and unicodedata.normalize("NFC", username).casefold() in folded:
        raise PasswordRuleError("the password contains the username")
    if any(word in folded for word in APP_WORDS):
        raise PasswordRuleError("the password contains the app's name")
    if folded in _blocklist():
        raise PasswordRuleError("the password is on the list of commonly used passwords")
    return password
