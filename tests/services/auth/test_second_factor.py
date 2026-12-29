# Standard library
import logging
from collections.abc import Callable

# Third party
import pytest
from sqlalchemy import Engine

# Internal
from app.services.auth import credentials, second_factor, totp
from app.services.auth.errors import TwoFactorStateError
from app.services.auth.second_factor import LOCK_AFTER, Factor, Proof, Refused
from tests.conftest import AT, SENTINEL_SEED, code
from tests.services.auth.conftest import sql, turn_on


def factor_of(engine: Engine) -> Factor:
    found = second_factor.read_factor(engine, 1)
    assert found is not None
    return found


def on(failures: int = 0, secret: str = SENTINEL_SEED) -> Factor:
    return Factor(1, "h", secret, None, failures)


def last_step(engine: Engine) -> object:
    return sql(engine, "SELECT totp_last_step FROM app_user")[0][0]


def failures(engine: Engine) -> object:
    return sql(engine, "SELECT totp_failures FROM app_user")[0][0]


def grouped(code: str) -> str:
    return "-".join(code[i : i + 4] for i in range(0, len(code), 4))


def test_recovery_codes_are_ten_distinct_26_letter_base32_codes() -> None:
    codes = second_factor.new_recovery_codes()
    assert len(codes) == 10 and len(set(codes)) == 10
    assert all(second_factor.recovery_hash(c) == credentials.digest(c) for c in codes)


@pytest.mark.parametrize(
    "typed",
    [
        str.lower,
        grouped,
        lambda c: " ".join(grouped(c).split("-")),
        lambda c: c,
        lambda c: "\t" + "\n".join(grouped(c).split("-")) + "\n",
        lambda c: grouped(c).replace("-", "\t", 2).replace("-", " ", 1),
    ],
)
def test_a_recovery_code_is_forgiven_its_case_spaces_and_dashes(
    typed: Callable[[str], str],
) -> None:
    canonical = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    assert second_factor.recovery_hash(typed(canonical)) == credentials.digest(canonical)


@pytest.mark.parametrize(
    "typed",
    [
        "A" * 25,
        "A" * 27,
        "A" * 25 + "1",
        "A" * 25 + "_",
        "A" * 25 + "é",
        "",
        grouped("A" * 25 + "é"),
        "A" * 25 + "\té",
    ],
)
def test_text_that_cannot_be_a_recovery_code_has_no_hash(typed: str) -> None:
    assert second_factor.recovery_hash(typed) is None


@pytest.mark.parametrize("failures", [0, 99])
def test_a_right_code_below_the_lock_is_a_proof_of_its_step(wall: None, failures: int) -> None:
    proof = second_factor.proof_for(on(failures), code())
    assert proof.step is not None and proof.kind == "totp"


@pytest.mark.parametrize("failures", [LOCK_AFTER, LOCK_AFTER + 1])
def test_at_the_lock_a_right_authenticator_code_is_refused_and_a_recovery_code_is_not(
    wall: None, failures: int
) -> None:
    with pytest.raises(Refused) as refused:
        second_factor.proof_for(on(failures), code())
    assert refused.value.reason == "locked" and refused.value.counts
    proof = second_factor.proof_for(on(failures), "A" * 26)
    assert proof.recovery_hash == credentials.digest("A" * 26) and proof.kind == "recovery"


def test_a_missing_code_is_refused_and_counts() -> None:
    with pytest.raises(Refused) as refused:
        second_factor.proof_for(on(), None)
    assert (refused.value.reason, refused.value.counts) == ("missing", True)


@pytest.mark.parametrize("typed", ["", "   ", " \t\n"])
def test_a_blank_code_is_refused_as_missing_and_counts(typed: str) -> None:
    with pytest.raises(Refused) as refused:
        second_factor.proof_for(on(), typed)
    assert (refused.value.reason, refused.value.counts) == ("missing", True)
    assert str(refused.value) == "this account needs its two-factor code"


SPACED = ["{0} {1}", " {0}{1} ", "\t{0} {1}\n", "{0}-{1}", "{0}\t{1}", "{0}\n{1}"]


@pytest.mark.parametrize("form", SPACED)
def test_a_code_typed_with_spaces_or_surrounding_whitespace_is_a_proof(
    wall: None, form: str
) -> None:
    right = code()
    proof = second_factor.proof_for(on(), form.format(right[:3], right[3:]))
    assert proof.step == totp.step_at(AT)


@pytest.mark.parametrize("typed", ["000000", "A" * 25, "12345"])
def test_a_wrong_code_is_refused_and_counts(wall: None, typed: str) -> None:
    assert typed != code()
    with pytest.raises(Refused) as refused:
        second_factor.proof_for(on(), typed)
    assert (refused.value.reason, refused.value.counts) == ("wrong_code", True)


def test_an_unreadable_secret_is_refused_without_counting_and_with_a_warning(
    wall: None, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="app.auth")
    with pytest.raises(Refused) as refused:
        second_factor.proof_for(on(secret="not base32 at all"), code())
    assert (refused.value.reason, refused.value.counts) == ("unreadable_secret", False)
    assert "stored two-factor secret unreadable; code refused user_id=1" in caplog.text


@pytest.mark.parametrize(("stored", "kept"), [(0, 0), (99, 99), (True, LOCK_AFTER), ("3", 100)])
def test_a_run_of_failures_read_back_as_anything_but_a_number_counts_as_locked(
    stored: object, kept: int
) -> None:
    assert Factor.from_row((1, "h", None, None, stored)).failures == kept


def test_an_authenticator_step_is_used_once_and_never_an_older_one_after_it(
    engine: Engine,
) -> None:
    turn_on(engine)
    factor = factor_of(engine)
    assert last_step(engine) is None
    assert second_factor.consume_now(engine, factor, Proof(step=10))
    assert not second_factor.consume_now(engine, factor, Proof(step=10))
    assert not second_factor.consume_now(engine, factor, Proof(step=9))
    assert last_step(engine) == 10
    assert second_factor.consume_now(engine, factor, Proof(step=11))
    assert last_step(engine) == 11


def test_a_used_step_clears_the_run_of_failures_and_a_lock_blocks_it(engine: Engine) -> None:
    turn_on(engine)
    sql(engine, "UPDATE app_user SET totp_failures = 99")
    assert second_factor.consume_now(engine, factor_of(engine), Proof(step=1))
    assert failures(engine) == 0
    sql(engine, "UPDATE app_user SET totp_failures = ?", LOCK_AFTER)
    assert not second_factor.consume_now(engine, factor_of(engine), Proof(step=2))


def test_a_code_is_not_used_up_once_the_password_or_secret_changed(engine: Engine) -> None:
    codes = turn_on(engine)
    factor = factor_of(engine)
    sql(engine, "UPDATE app_user SET password_hash = 'other'")
    assert not second_factor.consume_now(engine, factor, Proof(step=1))
    hashed = second_factor.recovery_hash(codes[0])
    assert not second_factor.consume_now(engine, factor, Proof(recovery_hash=hashed))
    assert second_factor.recovery_codes_left(engine, 1) == 10


def test_a_recovery_code_works_once_and_only_its_own_row_goes(engine: Engine) -> None:
    codes = turn_on(engine)
    factor = factor_of(engine)
    proof = Proof(recovery_hash=second_factor.recovery_hash(codes[3]))
    assert second_factor.consume_now(engine, factor, proof)
    assert not second_factor.consume_now(engine, factor, proof)
    assert second_factor.recovery_codes_left(engine, 1) == 9
    unknown = Proof(recovery_hash=credentials.digest("A" * 26))
    assert not second_factor.consume_now(engine, factor, unknown)
    assert second_factor.recovery_codes_left(engine, 1) == 9


@pytest.mark.parametrize(("before", "after"), [(50, 0), (LOCK_AFTER, LOCK_AFTER)])
def test_a_recovery_code_ends_a_run_of_failures_but_never_lifts_the_lock(
    engine: Engine, before: int, after: int
) -> None:
    codes = turn_on(engine)
    sql(engine, "UPDATE app_user SET totp_failures = ?", before)
    proof = Proof(recovery_hash=second_factor.recovery_hash(codes[0]))
    assert second_factor.consume_now(engine, factor_of(engine), proof)
    assert failures(engine) == after


def test_the_lock_line_is_logged_once_as_the_run_reaches_100(
    engine: Engine, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="app.auth")
    turn_on(engine)
    sql(engine, "UPDATE app_user SET totp_failures = 98")
    for _ in range(3):
        second_factor.refused(engine, factor_of(engine), Refused("wrong_code", "x"), "192.0.2.1")
    assert failures(engine) == 101
    messages = [r.getMessage() for r in caplog.records]
    assert [m for m in messages if "locked" in m] == [
        "authenticator codes locked after 100 wrong codes in a row user_id=1; a recovery code "
        "can turn two-factor off, or run `user reset-password --disable-totp`"
    ]
    assert "two-factor code refused reason=wrong_code user_id=1 ip=192.0.2.1 failures=99" in (
        messages
    )


def test_a_refusal_that_does_not_count_or_comes_with_two_factor_off_adds_nothing(
    engine: Engine, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="app.auth")
    second_factor.refused(engine, factor_of(engine), Refused("wrong_code", "x"), "192.0.2.1")
    turn_on(engine)
    refusal = Refused("unreadable_secret", "x", counts=False)
    second_factor.refused(engine, factor_of(engine), refusal, "192.0.2.1")
    assert failures(engine) == 0
    assert "reason=unreadable_secret user_id=1 ip=192.0.2.1 failures=-" in caplog.text


def test_state_reports_off_pending_on_and_locked_and_never_the_secret(engine: Engine) -> None:
    off = {"enabled": False, "pending": False, "locked": False, "recovery_codes_left": 0}
    assert second_factor.state(engine, 1) == off
    secret, _uri = second_factor.start(engine, 1, "owner")
    assert second_factor.state(engine, 1) == {**off, "pending": True}
    turn_on(engine)
    state = second_factor.state(engine, 1)
    assert state == {**off, "enabled": True, "recovery_codes_left": 10}
    assert secret not in repr(state) and SENTINEL_SEED not in repr(state)
    sql(engine, "UPDATE app_user SET totp_failures = ?", LOCK_AFTER)
    assert second_factor.state(engine, 1)["locked"] is True


def test_starting_again_replaces_the_waiting_secret_but_never_a_live_one(engine: Engine) -> None:
    first, _ = second_factor.start(engine, 1, "owner")
    second, _ = second_factor.start(engine, 1, "owner")
    assert first != second
    assert sql(engine, "SELECT totp_pending_secret FROM app_user") == [(second,)]
    turn_on(engine)
    with pytest.raises(TwoFactorStateError, match="already on"):
        second_factor.start(engine, 1, "owner")
    assert sql(engine, "SELECT totp_pending_secret FROM app_user") == [(second,)]


@pytest.mark.parametrize(
    ("secret", "pending", "error"),
    [(SENTINEL_SEED, SENTINEL_SEED, "already on"), (None, None, "first"), (None, "x", "first")],
)
def test_confirming_needs_a_waiting_secret_and_two_factor_off(
    wall: None, secret: str | None, pending: str | None, error: str
) -> None:
    with pytest.raises(TwoFactorStateError, match=error):
        second_factor.pending_step(Factor(1, "h", secret, pending, 0), code())


def test_the_first_code_of_the_waiting_secret_confirms_it_and_a_wrong_one_does_not(
    wall: None,
) -> None:
    waiting = Factor(1, "h", None, SENTINEL_SEED, 0)
    assert second_factor.pending_step(waiting, code(1)) == totp.step_at(AT) + 1
    with pytest.raises(Refused):
        second_factor.pending_step(waiting, code(2))


@pytest.mark.parametrize("form", SPACED)
def test_the_first_code_typed_with_spaces_still_confirms_the_waiting_secret(
    wall: None, form: str
) -> None:
    right = code()
    waiting = Factor(1, "h", None, SENTINEL_SEED, 0)
    assert second_factor.pending_step(waiting, form.format(right[:3], right[3:])) == totp.step_at(
        AT
    )


@pytest.mark.parametrize(
    ("typed", "reason"), [("", "missing"), ("   ", "missing"), ("1", "wrong_code")]
)
def test_a_blank_first_code_is_missing_and_a_wrong_one_is_wrong(
    wall: None, typed: str, reason: str
) -> None:
    with pytest.raises(Refused) as refused:
        second_factor.pending_step(Factor(1, "h", None, SENTINEL_SEED, 0), typed)
    assert refused.value.reason == reason


def test_a_refusal_after_two_factor_was_turned_off_meanwhile_writes_and_locks_nothing(
    engine: Engine, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="app.auth")
    turn_on(engine)
    factor = factor_of(engine)
    sql(engine, "UPDATE app_user SET totp_secret = NULL, totp_failures = 99")
    second_factor.refused(engine, factor, Refused("wrong_code", "x"), "192.0.2.1")
    assert failures(engine) == 99
    assert [r.getMessage() for r in caplog.records] == [
        "two-factor code refused reason=wrong_code user_id=1 ip=192.0.2.1 failures=-"
    ]


@pytest.mark.parametrize(
    "typed",
    [
        "ABCDEFGHIJKLMNOPQRSTUVWXYZ".lower().replace("i", "\u0131"),
        "ABCDEFGHIJKLMNOPQRSTUVWXYZ".replace("S", "\u017f"),
        grouped("ABCDEFGHIJKLMNOPQRSTUVWXYZ".lower().replace("i", "\u0131")),
    ],
)
def test_a_non_ascii_letter_that_upper_cases_to_a_code_letter_is_refused(typed: str) -> None:
    assert typed.upper().replace("-", "") == "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    assert second_factor.recovery_hash(typed) is None
