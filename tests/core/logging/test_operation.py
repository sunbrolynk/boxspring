# Standard library
import importlib
import logging
import re
from types import SimpleNamespace

# Third party
import pytest

# Internal
from app.core.logging import (
    Op,
    bound,
    budget,
    current_actor,
    current_op,
    elapsed_ms,
    fields_text,
    operation,
)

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


def test_elapsed_ms_refuses_to_guess_without_an_operation() -> None:
    with pytest.raises(RuntimeError, match="no operation is running"):
        elapsed_ms()


def test_elapsed_ms_is_the_running_operations_time(ticks: Ticks) -> None:
    with bound(Op("x")):
        ticks.now += 1.234
        assert elapsed_ms() == 1234


def test_bound_puts_back_the_op_and_actor_even_when_the_block_raises() -> None:
    outer_op, outer_actor = Op("outer"), "cli"
    with bound(outer_op, outer_actor):
        with pytest.raises(ValueError), bound(Op("inner"), "worker"):
            assert current_actor.get() == "worker"
            raise ValueError
        assert current_op.get() is outer_op and current_actor.get() == outer_actor
        with bound(Op("no actor")):
            assert current_actor.get() == outer_actor
    assert current_op.get() is None and current_actor.get() is None


def test_a_budgeted_operation_writes_no_start_and_puts_its_fields_on_the_end_line(
    caplog: pytest.LogCaptureFixture, ticks: Ticks
) -> None:
    caplog.set_level(logging.INFO)
    with operation("log_in", refusal_budget="refused sign-in", via="browser"):
        pass
    with operation("log_in", refusal_budget="refused sign-in", via="browser") as op:
        op.refused("wrong password")
    assert op_lines(caplog) == [
        (logging.INFO, "log_in end outcome=success duration_ms=0 via=browser"),
        (
            logging.WARNING,
            'log_in end outcome=refused duration_ms=0 via=browser reason="wrong password"',
        ),
    ]


def test_budgeted_refusals_stop_at_the_budget_and_successes_are_never_counted(
    caplog: pytest.LogCaptureFixture, ticks: Ticks, monkeypatch: pytest.MonkeyPatch
) -> None:
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(budget, "_budget", budget.WarningBudget(lambda: 0.0))
    for _ in range(12):
        with operation("log_in", refusal_budget="refused sign-in") as op:
            op.refused("wrong password")
        with operation("log_in", refusal_budget="refused sign-in"):
            pass
    lines = op_lines(caplog)
    assert len([m for _l, m in lines if "outcome=refused" in m]) == 10
    assert len([m for _l, m in lines if "outcome=success" in m]) == 12
