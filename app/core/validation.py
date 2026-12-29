"""The general checks: strict ints, row ids and short decimal strings."""

# Standard library
from typing import TypeGuard

# SQLite's largest integer: a bigger value overflows in the driver instead of failing cleanly.
MAX_SQLITE_INTEGER = 2**63 - 1


def is_int_in(value: object, low: int, high: float) -> TypeGuard[int]:
    """True for a real int (not a bool) between low and high inclusive."""
    return isinstance(value, int) and not isinstance(value, bool) and low <= value <= high


def is_row_id(value: object) -> TypeGuard[int]:
    """True for an id any table could hold: a whole number from 1 to MAX_SQLITE_INTEGER."""
    return is_int_in(value, 1, MAX_SQLITE_INTEGER)


def parse_decimal(text: str, *, max_digits: int) -> int | None:
    """The int in a string of at most max_digits ASCII digits, else None."""
    if 0 < len(text) <= max_digits and text.isascii() and text.isdigit():
        return int(text)
    return None
