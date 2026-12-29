"""Time-based one-time codes (RFC 6238): HMAC-SHA1, 6 digits, a 30 second step.

No function here reads the clock: the time is passed in as Unix seconds from the wall clock,
never a monotonic clock, because the authenticator app counts from the Unix epoch too.
"""

# Standard library
import base64
import hashlib
import hmac
import re
import secrets
import struct
from urllib.parse import quote, urlencode

DIGITS = 6
PERIOD = 30
# One step either side allows for network delay and clock drift, as RFC 6238 recommends.
# ASVS 6.5.5 limits a code to a 30 second lifetime; this window allows longer, for usability.
WINDOW = 1
ISSUER = "Boxspring"
SECRET_BYTES = 20
_CODE = re.compile(r"[0-9]{6}")
_GROUPING = re.compile(r"[\s-]")
# Exactly what new_secret writes; anything else read back is refused, never guessed at.
_SECRET = re.compile(r"[A-Z2-7]{32}")


def new_secret() -> str:
    """160 random bits in base32, the form authenticator apps take."""
    return base64.b32encode(secrets.token_bytes(SECRET_BYTES)).decode("ascii")


def decode_secret(secret: object) -> bytes | None:
    """The key behind a stored secret, or None when it is not one new_secret could have made."""
    if not isinstance(secret, str) or not _SECRET.fullmatch(secret):
        return None
    return base64.b32decode(secret)


def typed(code: str) -> str:
    """Any typed code without whitespace or dashes, so it can be typed back grouped the way it
    was shown ("123 456", "ABCD-EFGH").
    """
    return _GROUPING.sub("", code)


def is_code(code: str) -> bool:
    """Six ASCII digits; str.isdigit would also take digits from other scripts."""
    return _CODE.fullmatch(code) is not None


def step_at(unix_seconds: float) -> int:
    return int(unix_seconds // PERIOD)


def code_at(key: bytes, step: int) -> str:
    """The code for one step (RFC 4226 HOTP with the step as the counter)."""
    mac = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    offset = mac[-1] & 0x0F
    value = struct.unpack(">I", mac[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(value % 10**DIGITS).zfill(DIGITS)


def matching_step(key: bytes, code: str, unix_seconds: float) -> int | None:
    """The step within the window whose code this is, or None.

    Every step in the window is computed and compared in constant time, so how long this
    takes says nothing about which step matched or how much of the code was right.
    """
    if not is_code(code):
        return None
    now = step_at(unix_seconds)
    found = None
    for step in range(now - WINDOW, now + WINDOW + 1):
        if hmac.compare_digest(code_at(key, step), code):
            found = step
    return found


def otpauth_uri(secret: str, username: str) -> str:
    """The otpauth:// address an authenticator app reads, usually from a QR code."""
    label = quote(f"{ISSUER}:{username}", safe="")
    query = urlencode(
        {
            "secret": secret,
            "issuer": ISSUER,
            "algorithm": "SHA1",
            "digits": DIGITS,
            "period": PERIOD,
        }
    )
    return f"otpauth://totp/{label}?{query}"
