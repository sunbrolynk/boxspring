# Standard library
import math

# Third party
import pytest

# Internal
from app.core.validation import MAX_SQLITE_INTEGER, is_int_in, is_row_id, parse_decimal


@pytest.mark.parametrize("value", [0, 1, 16, 10**100])
def test_any_whole_number_from_low_up_passes_an_infinite_high(value: int) -> None:
    assert is_int_in(value, 0, math.inf) is True


@pytest.mark.parametrize("value", [True, False, -1, 1.0, math.inf, "5", None])
def test_bools_negatives_floats_and_text_fail_even_with_an_infinite_high(value: object) -> None:
    assert is_int_in(value, 0, math.inf) is False


def test_a_finite_range_includes_both_ends_and_nothing_past_them() -> None:
    assert [is_int_in(value, 1, 16) for value in (0, 1, 16, 17)] == [False, True, True, False]


@pytest.mark.parametrize(
    ("value", "ok"),
    [
        (1, True),
        (MAX_SQLITE_INTEGER, True),
        (0, False),
        (-1, False),
        (MAX_SQLITE_INTEGER + 1, False),
        (True, False),
        (None, False),
        ("1", False),
        (1.0, False),
    ],
)
def test_a_row_id_is_a_whole_number_from_1_to_sqlites_largest_integer(
    value: object, ok: bool
) -> None:
    assert MAX_SQLITE_INTEGER == 2**63 - 1
    assert is_row_id(value) is ok


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("0", 0),
        ("007", 7),
        ("2147483647", 2**31 - 1),
        ("9999999999", 9_999_999_999),
        ("", None),
        ("12345678901", None),
        ("-1", None),
        ("+1", None),
        (" 1", None),
        ("1.0", None),
        ("１２", None),
        ("١٢٣", None),
        ("²", None),
        ("0x1", None),
    ],
)
def test_parse_decimal_reads_only_short_ascii_digit_strings(
    text: str, expected: int | None
) -> None:
    assert parse_decimal(text, max_digits=10) == expected
