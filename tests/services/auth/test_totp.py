# Standard library
import hmac
from urllib.parse import parse_qs, urlsplit

# Third party
import pytest

# Internal
from app.services.auth import totp

# RFC 6238 appendix B, SHA1 with the ASCII seed below; a 6-digit code is the last six digits.
RFC_SEED = b"12345678901234567890"
RFC_VECTORS = [
    (59, "94287082"),
    (1111111109, "07081804"),
    (1111111111, "14050471"),
    (1234567890, "89005924"),
    (2000000000, "69279037"),
    (20000000000, "65353130"),
]


@pytest.mark.parametrize(("unix_seconds", "eight_digits"), RFC_VECTORS)
def test_codes_match_the_rfc_6238_vectors(unix_seconds: int, eight_digits: str) -> None:
    assert totp.code_at(RFC_SEED, totp.step_at(unix_seconds)) == eight_digits[-6:]


@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_a_code_from_one_step_either_side_matches_with_its_own_step(offset: int) -> None:
    at = 1111111111
    step = totp.step_at(at) + offset
    assert totp.matching_step(RFC_SEED, totp.code_at(RFC_SEED, step), at) == step


@pytest.mark.parametrize("offset", [-2, 2])
def test_a_code_two_steps_away_does_not_match(offset: int) -> None:
    at = 1111111111
    code = totp.code_at(RFC_SEED, totp.step_at(at) + offset)
    assert totp.matching_step(RFC_SEED, code, at) is None


def test_the_step_changes_exactly_on_a_30_second_boundary() -> None:
    assert totp.step_at(29.999) == 0
    assert totp.step_at(30) == 1


@pytest.mark.parametrize(
    "code", ["", "12345", "1234567", "12345a", " 123456", "١٢٣٤٥٦", "123456\n"]
)
def test_only_six_ascii_digits_are_a_code(code: str) -> None:
    assert not totp.is_code(code)
    assert totp.matching_step(RFC_SEED, code, 59) is None


@pytest.mark.parametrize(
    ("code", "cleaned"),
    [
        ("123 456", "123456"),
        (" 123456 ", "123456"),
        ("\t123 456\n", "123456"),
        ("1 2 3 4 5 6", "123456"),
        ("123-456", "123456"),
        ("123\t456", "123456"),
        ("123\n456", "123456"),
        ("abcd-EFGH ijkl", "abcdEFGHijkl"),
        ("   ", ""),
        ("", ""),
    ],
)
def test_a_typed_code_loses_its_whitespace_and_dashes(code: str, cleaned: str) -> None:
    assert totp.typed(code) == cleaned


@pytest.mark.parametrize("code", ["123_456", "123.456", "123/456"])
def test_a_typed_code_keeps_anything_that_is_not_whitespace_or_a_dash(code: str) -> None:
    assert totp.typed(code) == code
    assert not totp.is_code(totp.typed(code))


@pytest.mark.parametrize("code", ["123 456", " 123456", "123456 ", "123-456"])
def test_a_grouped_code_is_a_code_only_once_typed_cleans_it(code: str) -> None:
    assert not totp.is_code(code)
    assert totp.is_code(totp.typed(code))


def test_a_new_secret_is_160_bits_of_base32_that_decodes_back() -> None:
    secret = totp.new_secret()
    assert len(secret) == 32
    key = totp.decode_secret(secret)
    assert key is not None and len(key) == totp.SECRET_BYTES
    assert totp.new_secret() != secret


@pytest.mark.parametrize(
    "stored", [None, 7, "", "A" * 31, "A" * 33, "a" * 32, "1" * 32, "A" * 31 + "="]
)
def test_a_stored_secret_that_new_secret_could_not_have_made_is_refused(stored: object) -> None:
    assert totp.decode_secret(stored) is None


def test_the_otpauth_address_names_the_issuer_and_escapes_the_username() -> None:
    uri = totp.otpauth_uri("A" * 32, "me&you:x")
    assert uri.startswith("otpauth://totp/Boxspring%3Ame%26you%3Ax?")
    assert "issuer=Boxspring" in uri
    assert "secret=" + "A" * 32 in uri
    assert "digits=6" in uri and "period=30" in uri and "algorithm=SHA1" in uri


@pytest.mark.parametrize(("offset", "found"), [(-1, True), (0, True), (1, True), (2, False)])
def test_every_step_in_the_window_is_compared_in_constant_time_whichever_matches(
    monkeypatch: pytest.MonkeyPatch, offset: int, found: bool
) -> None:
    compared: list[tuple[str, str]] = []
    real = hmac.compare_digest

    def spy(a: str, b: str) -> bool:
        compared.append((a, b))
        return real(a, b)

    monkeypatch.setattr(hmac, "compare_digest", spy)
    at = 1111111111
    step = totp.step_at(at) + offset
    code = totp.code_at(RFC_SEED, step)
    assert totp.matching_step(RFC_SEED, code, at) == (step if found else None)
    assert [b for _a, b in compared] == [code] * 3


def test_the_issuer_is_boxspring_in_both_the_label_and_the_issuer_field() -> None:
    parts = urlsplit(totp.otpauth_uri("A" * 32, "owner"))
    assert (parts.scheme, parts.netloc, parts.path) == ("otpauth", "totp", "/Boxspring%3Aowner")
    assert parse_qs(parts.query)["issuer"] == ["Boxspring"]
