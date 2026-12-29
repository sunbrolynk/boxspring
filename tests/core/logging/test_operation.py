# Standard library
import importlib
import logging
import re
from types import SimpleNamespace

# Third party
import pytest

# Internal
from app.core.logging import current_actor, current_op, fields_text, operation

# The package re-exports operation(), which hides the module of the same name.
operation_module = importlib.import_module("app.core.logging.operation")


class Ticks:
    """Stands in for time.monotonic inside operation(): moves only when a test moves it."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def ticks(monkeypatch: pytest.MonkeyPatch) -> Ticks:
    fake = Ticks()
    monkeypatch.setattr(operation_module, "time", SimpleNamespace(monotonic=fake.monotonic))
    return fake


def op_lines(caplog: pytest.LogCaptureFixture) -> list[tuple[int, str]]:
    return [(r.levelno, r.getMessage()) for r in caplog.records if r.name == "app.operation"]


def test_a_successful_operation_writes_one_start_and_one_end_with_its_fields(
    caplog: pytest.LogCaptureFixture, ticks: Ticks
) -> None:
    caplog.set_level(logging.INFO)
    with operation("settings change", "user:3", keys="TIMEZONE") as op:
        assert re.fullmatch(r"[0-9a-f]{8}", op.id) and current_op.get() is op
        ticks.now += 0.812
        op.set(changed=1)
    assert op_lines(caplog) == [
        (logging.INFO, "settings change start keys=TIMEZONE"),
        (logging.INFO, "settings change end outcome=success duration_ms=812 changed=1"),
    ]


def test_a_refused_operation_ends_refused_with_its_reason(
    caplog: pytest.LogCaptureFixture, ticks: Ticks
) -> None:
    caplog.set_level(logging.INFO)
    with operation("x") as op:
        op.refused("queue full")
    assert op_lines(caplog)[-1] == (
        logging.INFO,
        'x end outcome=refused duration_ms=0 reason="queue full"',
    )


def test_an_exception_ends_the_operation_failed_and_goes_on_up(
    caplog: pytest.LogCaptureFixture, ticks: Ticks
) -> None:
    caplog.set_level(logging.INFO)
    with pytest.raises(OSError), operation("x"):
        raise OSError("disk gone")
    assert op_lines(caplog) == [
        (logging.INFO, "x start"),
        (logging.WARNING, "x end outcome=failed duration_ms=0 error_type=OSError"),
    ]


def test_ctrl_c_ends_the_operation_stopped(caplog: pytest.LogCaptureFixture, ticks: Ticks) -> None:
    caplog.set_level(logging.INFO)
    with pytest.raises(KeyboardInterrupt), operation("x"):
        raise KeyboardInterrupt
    assert op_lines(caplog) == [
        (logging.INFO, "x start"),
        (logging.INFO, "x end outcome=stopped duration_ms=0 reason=interrupted"),
    ]


def test_the_first_word_on_how_it_ended_wins(
    caplog: pytest.LogCaptureFixture, ticks: Ticks
) -> None:
    caplog.set_level(logging.INFO)
    with pytest.raises(RuntimeError), operation("x") as op:
        op.refused("first")
        op.failed("second")
        raise RuntimeError
    assert op_lines(caplog)[-1] == (
        logging.INFO,
        "x end outcome=refused duration_ms=0 reason=first",
    )


@pytest.mark.parametrize(("elapsed", "slow"), [(2.0, False), (2.001, True)])
def test_only_an_operation_over_its_slow_limit_warns(
    caplog: pytest.LogCaptureFixture, ticks: Ticks, elapsed: float, slow: bool
) -> None:
    caplog.set_level(logging.INFO)
    with operation("x", slow_seconds=2.0):
        ticks.now += elapsed
    level, end = op_lines(caplog)[-1]
    assert (level == logging.WARNING) is slow
    assert end.endswith(" slow=true") is slow


def test_the_actor_and_op_are_put_back_after_the_operation(ticks: Ticks) -> None:
    outer = current_actor.set("cli")
    try:
        with pytest.raises(ValueError), operation("x", "worker"):
            assert current_actor.get() == "worker"
            raise ValueError
        assert current_actor.get() == "cli" and current_op.get() is None
        with operation("y"):
            assert current_actor.get() == "cli"
    finally:
        current_actor.reset(outer)


@pytest.mark.parametrize(
    ("value", "shown"),
    [("plain", "plain"), ("two words", '"two words"'), ("", '""'), ('a"b', '"a\\"b"'), (5, 5)],
)
def test_a_value_with_a_space_a_quote_or_nothing_is_quoted(value: object, shown: object) -> None:
    assert fields_text({"key": value}) == (" key=%s", (shown,))
