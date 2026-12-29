# Standard library
import itertools
import logging

# Third party
import pytest

# Internal
from app.services.auth import throttle as throttle_module
from app.services.auth.errors import ThrottledError
from app.services.auth.throttle import Throttle
from tests.conftest import FakeClock

IP, OTHER_IP = "192.0.2.10", "192.0.2.99"
NAME = "victim-name-3c9a"


def retry_after(throttle: Throttle, ip: str, username: str | None = None) -> int | None:
    """Seconds the throttle asks to wait, None when the attempt may go ahead."""
    try:
        throttle.check(ip, username)
    except ThrottledError as error:
        assert error.headers == {"Retry-After": str(error.retry_after)}
        return error.retry_after
    return None


def test_an_address_gets_nine_failures_free_and_waits_after_the_tenth(clock: FakeClock) -> None:
    throttle = Throttle(clock)
    for _ in range(9):
        throttle.failed(IP)
    assert retry_after(throttle, IP) is None
    throttle.failed(IP)
    assert retry_after(throttle, IP) == 60
    assert retry_after(throttle, OTHER_IP) is None


def test_an_address_may_try_again_once_its_first_failure_leaves_the_minute(
    clock: FakeClock,
) -> None:
    throttle = Throttle(clock)
    throttle.failed(IP)
    clock.now += 30
    for _ in range(9):
        throttle.failed(IP)
    clock.now += 29
    assert retry_after(throttle, IP) == 1
    clock.now += 1
    assert retry_after(throttle, IP) is None
    throttle.failed(IP)
    assert retry_after(throttle, IP) == 30


_addresses = itertools.count()


def fail_as(throttle: Throttle, count: int) -> None:
    """count failures for NAME, each from a new address so only the username counts."""
    for _ in range(count):
        throttle.failed(f"198.51.100.{next(_addresses)}", NAME)


def test_a_username_waits_after_five_failures_doubling_from_1_second_to_15_minutes(
    clock: FakeClock,
) -> None:
    throttle = Throttle(clock)
    fail_as(throttle, 4)
    assert retry_after(throttle, OTHER_IP, NAME) is None
    waits = []
    for _ in range(13):
        fail_as(throttle, 1)
        wait = retry_after(throttle, OTHER_IP, NAME)
        assert wait is not None
        waits.append(wait)
        clock.now += wait - 0.5
        assert retry_after(throttle, OTHER_IP, NAME) is not None
        clock.now += 0.5
        assert retry_after(throttle, OTHER_IP, NAME) is None
    assert waits == [1, 2, 4, 8, 16, 32, 64, 128, 256, 512, 900, 900, 900]


def test_a_long_streak_stays_at_the_cap_and_is_never_a_lockout(clock: FakeClock) -> None:
    throttle = Throttle(clock)
    fail_as(throttle, 200)
    assert retry_after(throttle, OTHER_IP, NAME) == 900
    clock.now += 900
    assert retry_after(throttle, OTHER_IP, NAME) is None


def test_the_username_wait_applies_whatever_address_it_comes_from(clock: FakeClock) -> None:
    throttle = Throttle(clock)
    fail_as(throttle, 5)
    assert retry_after(throttle, "203.0.113.1", NAME) == 1
    assert retry_after(throttle, "203.0.113.1", "someone-else") is None


def test_a_success_clears_both_the_address_and_the_username(clock: FakeClock) -> None:
    throttle = Throttle(clock)
    for _ in range(10):
        throttle.failed(IP, NAME)
    assert retry_after(throttle, IP, NAME) is not None
    throttle.succeeded(IP, NAME)
    assert retry_after(throttle, IP, NAME) is None
    # The streak starts over: four more failures are free again.
    for _ in range(4):
        throttle.failed(IP, NAME)
    assert retry_after(throttle, IP, NAME) is None


def test_past_the_key_limit_the_oldest_username_goes_but_the_busy_address_stays(
    clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    throttle = Throttle(clock)
    fail_as(throttle, 5)
    assert retry_after(throttle, OTHER_IP, NAME) == 1
    for number in range(throttle_module.MAX_KEYS):
        throttle.failed(IP, f"cycled-{number}")
    assert len(throttle._records) == throttle_module.MAX_KEYS
    assert retry_after(throttle, OTHER_IP, NAME) is None
    assert retry_after(throttle, IP) == 60


def test_one_warning_per_waiting_period_naming_the_address_never_the_username(
    clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="app.auth")
    throttle = Throttle(clock)
    fail_as(throttle, 5)
    for _ in range(3):
        retry_after(throttle, OTHER_IP, NAME)
    lines = [r for r in caplog.records if r.name == "app.auth"]
    assert [r.getMessage() for r in lines] == [
        f"auth attempts throttled reason=username ip={OTHER_IP} retry_after=1"
    ]
    assert lines[0].levelno == logging.WARNING
    clock.now += 1
    fail_as(throttle, 1)
    retry_after(throttle, OTHER_IP, NAME)
    retry_after(throttle, OTHER_IP, NAME)
    assert len([r for r in caplog.records if r.name == "app.auth"]) == 2
    assert NAME not in caplog.text


def test_the_longer_of_two_waits_is_the_one_given(clock: FakeClock) -> None:
    throttle = Throttle(clock)
    for _ in range(10):
        throttle.failed(IP, NAME)
    # The username waits 32 s after ten failures; the address 60 s.
    assert retry_after(throttle, IP, NAME) == 60
    clock.now += 59
    assert retry_after(throttle, IP, NAME) == 1
