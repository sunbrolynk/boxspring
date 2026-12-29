# Standard library
import base64
import hashlib
import hmac
import secrets
import threading
import unicodedata
from typing import Any

# Third party
import pytest

# Internal
from app.services.auth import passwords
from app.services.auth.errors import BusyError, PasswordRuleError
from app.services.auth.passwords import Check
from tests.conftest import CHEAP_N_LOG2, CHEAP_PARALLELISM

PINNED_PASSWORD = "pinned vector password ü"
PINNED_SALT = bytes(range(16))
# hashlib.scrypt(PINNED_PASSWORD, salt=PINNED_SALT, n=2**15, r=8, p=3, dklen=32), worked out once.
PINNED_HASH = (
    "scrypt$ln=15,r=8,p=3$AAECAwQFBgcICQoLDA0ODw$ECqyX5MXlioMr91z0wsO1GDvYutJDgTvMlNd4JkgofE"
)
# RFC 7914 section 12, third vector (N=16384, r=8, p=1): the first 32 of its 64 bytes, which
# PBKDF2's first block makes the same as a 32-byte key.
RFC_KEY = bytes.fromhex("7023bdcb3afd7348461c06cd81fd38ebfda8fbba904f8e3ea9b543f6545da1f2")
GOOD = "plain words make a fine passphrase"
# The fallback hash under cheap_scrypt, for tests where its cost is not what is checked.
CHEAP = (CHEAP_N_LOG2, 8, CHEAP_PARALLELISM)


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode().rstrip("=")


def unb64(text: str) -> bytes:
    return base64.b64decode(text + "=" * (-len(text) % 4))


# OWASP Password Storage Cheat Sheet: the minimum p for each N at r=8. Not a constant N*p:
# 2**15 needs p=3, which is less work than 2**17 at p=1.
OWASP_MIN_P = {2**17: 1, 2**16: 2, 2**15: 3, 2**14: 5, 2**13: 10}


def owasp_floor(n: int, r: int, p: int) -> bool:
    return r == 8 and n in OWASP_MIN_P and p >= OWASP_MIN_P[n]


def derive_spy(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, int, int]]:
    """Record each scrypt the passwords module runs, as (n_log2, r, p)."""
    calls: list[tuple[int, int, int]] = []
    real = passwords._derive

    def spy(password: str, salt: bytes, n_log2: int, block_size: int, parallelism: int) -> bytes:
        calls.append((n_log2, block_size, parallelism))
        return real(password, salt, n_log2, block_size, parallelism)

    monkeypatch.setattr(passwords, "_derive", spy)
    return calls


def test_new_hashes_run_scrypt_with_the_pinned_parameters_and_memory_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[dict[str, Any]] = []
    real = hashlib.scrypt

    def scrypt(password: bytes, **options: Any) -> bytes:
        seen.append(options)
        return real(password, **options)

    monkeypatch.setattr(hashlib, "scrypt", scrypt)
    stored = passwords.hash_password(GOOD)
    [options] = seen
    assert {k: options[k] for k in ("n", "r", "p", "dklen", "maxmem")} == {
        "n": 2**15,
        "r": 8,
        "p": 3,
        "dklen": 32,
        "maxmem": 64 * 1024 * 1024,
    }
    assert len(options["salt"]) == 16
    scheme, params, salt, key = stored.split("$")
    assert (scheme, params) == ("scrypt", "ln=15,r=8,p=3")
    assert unb64(salt) == options["salt"] and len(unb64(key)) == 32


def test_the_parameters_meet_the_owasp_floor_that_p_1_at_n_2_15_misses() -> None:
    n, r, p = 2**passwords.N_LOG2, passwords.BLOCK_SIZE, passwords.PARALLELISM
    assert owasp_floor(n, r, p)
    assert not owasp_floor(2**15, 8, 1)
    assert not owasp_floor(2**15, 8, 2)
    assert not owasp_floor(2**17, 4, 1)
    # One lane's memory, 128 * r * N bytes, fits under the cap with room for OpenSSL's overhead.
    assert 128 * r * n < passwords.MAX_MEMORY == 64 * 1024 * 1024


def test_the_memory_cap_is_needed_since_the_default_one_refuses_these_parameters() -> None:
    with pytest.raises(ValueError, match="memory limit exceeded"):
        hashlib.scrypt(b"x", salt=PINNED_SALT, n=2**15, r=8, p=3, dklen=32)


def test_the_derivation_is_real_scrypt_by_the_rfc_7914_vector() -> None:
    key = passwords._derive("pleaseletmein", b"SodiumChloride", 14, 8, 1)
    assert key == RFC_KEY
    assert passwords._derive("pleaseletmeim", b"SodiumChloride", 14, 8, 1) != RFC_KEY


def test_a_fixed_salt_gives_the_pinned_string_and_it_checks_both_ways(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(secrets, "token_bytes", lambda size: PINNED_SALT[:size])
    assert passwords.hash_password(PINNED_PASSWORD) == PINNED_HASH
    monkeypatch.undo()
    assert passwords.check_password(PINNED_PASSWORD, PINNED_HASH) is Check.MATCH
    assert passwords.check_password(PINNED_PASSWORD + " ", PINNED_HASH) is Check.MISMATCH


def test_a_decomposed_password_matches_its_composed_form() -> None:
    decomposed = unicodedata.normalize("NFD", PINNED_PASSWORD)
    assert decomposed != PINNED_PASSWORD
    assert passwords.check_password(decomposed, PINNED_HASH) is Check.MATCH


def test_each_hash_gets_its_own_salt_and_both_still_match() -> None:
    first, second = passwords.hash_password(GOOD), passwords.hash_password(GOOD)
    assert first.split("$")[2] != second.split("$")[2]
    assert first.split("$")[3] != second.split("$")[3]
    assert passwords.check_password(GOOD, first) is Check.MATCH
    assert passwords.check_password(GOOD, second) is Check.MATCH


def test_the_key_comparison_is_constant_time(monkeypatch: pytest.MonkeyPatch) -> None:
    compared: list[tuple[bytes, bytes]] = []
    real = hmac.compare_digest

    def spy(a: bytes, b: bytes) -> bool:
        compared.append((a, b))
        return real(a, b)

    monkeypatch.setattr(hmac, "compare_digest", spy)
    assert passwords.check_password(PINNED_PASSWORD, PINNED_HASH) is Check.MATCH
    assert passwords.check_password("wrong", PINNED_HASH) is Check.MISMATCH
    assert len(compared) == 2


def tampered(field: int, value: str) -> str:
    parts = PINNED_HASH.split("$")
    parts[field] = value
    return "$".join(parts)


OUT_OF_BOUNDS = {
    "ln-21": tampered(1, "ln=21,r=8,p=3"),
    "ln-9": tampered(1, "ln=9,r=8,p=3"),
    "r-17": tampered(1, "ln=15,r=17,p=3"),
    "p-0": tampered(1, "ln=15,r=8,p=0"),
    "short-key": tampered(3, b64(bytes(31))),
    "long-key": tampered(3, b64(bytes(33))),
    "bad-base64": tampered(2, "A" * 25),
    "not-base64": tampered(2, "AAECAwQFBgcICQoLDA0OD!"),
    "other-scheme": PINNED_HASH.replace("scrypt$", "bcrypt$"),
    "empty": "",
}


@pytest.mark.parametrize("stored", OUT_OF_BOUNDS.values(), ids=OUT_OF_BOUNDS.keys())
def test_a_tampered_or_out_of_bounds_hash_is_unreadable_and_still_costs_one_full_hash(
    monkeypatch: pytest.MonkeyPatch, stored: str, cheap_scrypt: None
) -> None:
    calls = derive_spy(monkeypatch)
    assert passwords.check_password(PINNED_PASSWORD, stored) is Check.UNREADABLE
    assert calls == [CHEAP]
    assert passwords.needs_rehash(stored) is False


# Within the pattern's bounds, but each needs more than the 64 MiB a hash may take.
OVER_MEMORY = {
    "ln-16": tampered(1, "ln=16,r=8,p=3"),
    "ln-20": tampered(1, "ln=20,r=8,p=1"),
    "r-16": tampered(1, "ln=15,r=16,p=1"),
}


@pytest.mark.parametrize("stored", OVER_MEMORY.values(), ids=OVER_MEMORY.keys())
def test_a_stored_hash_asking_for_more_memory_than_the_cap_is_unreadable_not_an_error(
    monkeypatch: pytest.MonkeyPatch, stored: str, cheap_scrypt: None
) -> None:
    calls = derive_spy(monkeypatch)
    assert passwords.check_password(PINNED_PASSWORD, stored) is Check.UNREADABLE
    # Refused while reading it, so scrypt never even tries the stored parameters.
    assert calls == [CHEAP]


@pytest.mark.parametrize("stored", OVER_MEMORY.values(), ids=OVER_MEMORY.keys())
def test_scrypt_refusing_the_stored_parameters_is_unreadable_with_one_full_hash(
    monkeypatch: pytest.MonkeyPatch, stored: str, cheap_scrypt: None
) -> None:
    # Past the reading check, as with an OpenSSL whose memory sums differ from ours.
    monkeypatch.setattr(passwords, "_memory", lambda *_params: 0)
    calls = derive_spy(monkeypatch)
    assert passwords.check_password(PINNED_PASSWORD, stored) is Check.UNREADABLE
    assert len(calls) == 2 and calls[-1] == CHEAP


@pytest.mark.parametrize(
    ("params", "weaker"),
    [
        ("ln=14,r=8,p=3", True),
        ("ln=15,r=7,p=3", True),
        ("ln=15,r=8,p=2", True),
        ("ln=15,r=8,p=3", False),
        ("ln=16,r=8,p=3", False),
        ("ln=15,r=8,p=4", False),
    ],
)
def test_needs_rehash_only_for_weaker_parameters(params: str, weaker: bool) -> None:
    assert passwords.needs_rehash(tampered(1, params)) is weaker


def test_never_more_than_two_hashes_run_at_once_and_the_rest_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lock = threading.Lock()
    in_flight, most = 0, 0
    two_in, third_in, release = threading.Event(), threading.Event(), threading.Event()

    def scrypt(_password: bytes, **_options: Any) -> bytes:
        nonlocal in_flight, most
        with lock:
            in_flight += 1
            most = max(most, in_flight)
            if in_flight == 2:
                two_in.set()
            if in_flight == 3:
                third_in.set()
        release.wait(10)
        with lock:
            in_flight -= 1
        return bytes(32)

    monkeypatch.setattr(hashlib, "scrypt", scrypt)
    results: list[str] = []
    threads = [
        threading.Thread(target=lambda: results.append(passwords.hash_password(GOOD)))
        for _ in range(5)
    ]
    for thread in threads:
        thread.start()
    assert two_in.wait(10)
    # A third slot would open at once; give the other three every chance to take one.
    assert not third_in.wait(0.3)
    release.set()
    for thread in threads:
        thread.join(10)
    assert most == 2 and len(results) == 5


def test_no_slot_within_the_wait_raises_busy_and_a_freed_slot_works_again(
    monkeypatch: pytest.MonkeyPatch, cheap_scrypt: None
) -> None:
    monkeypatch.setattr(passwords, "SLOT_WAIT_SECONDS", 0.01)
    assert passwords._slots.acquire(timeout=1) and passwords._slots.acquire(timeout=1)
    try:
        with pytest.raises(BusyError, match="busy"):
            passwords.hash_password(GOOD)
    finally:
        passwords._slots.release()
        passwords._slots.release()
    assert passwords.hash_password(GOOD).startswith("scrypt$ln=10,")


def nfc_padded(length: int) -> str:
    """length code points after NFC, one more before: the last letter arrives decomposed."""
    text = "bcdfghjklmnpqrstvwxz" * 13
    return text[: length - 1] + "é"


ACCEPTED = {
    "15": "fifteen chars x",
    "256": ("abcdefghij" * 26)[:256],
    "15-after-nfc": nfc_padded(15),
    "256-after-nfc": nfc_padded(256),
    "two-characters-repeated": "ab" * 10,
    "near-blocklist": "1qaz2wsx3edc4rfv!",
    "unicode": "日本語の長い合言葉ですよね。。",
}
REFUSED = {
    "14": ("fourteen chars", "too short"),
    "14-after-nfc": (nfc_padded(14), "too short"),
    "257": (("abcdefghij" * 26)[:257], "too long"),
    "257-after-nfc": (nfc_padded(257), "too long"),
    "control": ("a perfectly long\x07password", "control characters"),
    "nul": ("a perfectly long\x00password", "control characters"),
    "lone-surrogate": ("a perfectly long\ud800password", "control characters"),
    "repeated": ("x" * 20, "one character repeated"),
    "username": ("my OWNER is long enough", "contains the username"),
    "username-casefold": ("the STRASSE password", "contains the username"),
    "nhentai": ("my NHentai collection 2026", "app's name"),
    "archivist": ("the long ARCHIVIST password", "app's name"),
    "boxspring": ("the long BoxSpring password", "app's name"),
    "blocklist": ("1QAZ2WSX3EDC4RFV", "commonly used"),
    "blocklist-lower": ("123456789987654321", "commonly used"),
}


@pytest.mark.parametrize("password", ACCEPTED.values(), ids=ACCEPTED.keys())
def test_a_password_inside_the_rules_comes_back_in_nfc(password: str) -> None:
    assert passwords.checked_password(password, "owner") == unicodedata.normalize("NFC", password)


@pytest.mark.parametrize(("password", "rule"), REFUSED.values(), ids=REFUSED.keys())
def test_a_password_breaking_a_rule_is_refused_by_name_without_repeating_it(
    password: str, rule: str
) -> None:
    username = "Straße" if "STRASSE" in password else "owner"
    with pytest.raises(PasswordRuleError, match=rule) as caught:
        passwords.checked_password(password, username)
    assert password not in str(caught.value)
    assert unicodedata.normalize("NFC", password) not in str(caught.value)


def test_the_username_rule_matches_a_casefolded_username_too() -> None:
    with pytest.raises(PasswordRuleError, match="username"):
        passwords.checked_password("a long password with owner", "OWNER")
    assert passwords.checked_password("a long password with owner", "")


def test_the_blocklist_is_casefolded_long_enough_and_bounded() -> None:
    entries = passwords._blocklist()
    assert 0 < len(entries) <= 3000
    assert all(len(e) >= 15 and e == unicodedata.normalize("NFC", e).casefold() for e in entries)
    lines = passwords.BLOCKLIST_PATH.read_text(encoding="utf-8").splitlines()
    assert any(line.startswith("# Licence: MIT") for line in lines)
    assert any(line.startswith("# SHA-256 of the source file: ") for line in lines)
