# Standard library
import logging

# Third party
import pytest

# Internal
from app.core.logging.budget import WarningBudget


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]


def test_the_eleventh_warning_of_a_kind_is_left_out_and_counted_in_the_next_window(
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = Clock()
    budget = WarningBudget(clock)
    logger = logging.getLogger("app.t")
    logged = [budget.warn(logger, "refused host", "refused host=%d", n) for n in range(12)]
    assert logged == [True] * 10 + [False] * 2
    assert warnings(caplog) == [f"refused host={n}" for n in range(10)]
    clock.now += 599.999
    assert budget.warn(logger, "refused host", "refused host=late") is False
    clock.now += 0.001
    caplog.clear()
    assert budget.warn(logger, "refused host", "refused host=next") is True
    assert budget.warn(logger, "refused host", "refused host=after") is True
    assert warnings(caplog) == [
        "suppressed 3 refused host warnings",
        "refused host=next",
        "refused host=after",
    ]


def test_each_kind_has_its_own_budget(caplog: pytest.LogCaptureFixture) -> None:
    budget = WarningBudget(Clock())
    logger = logging.getLogger("app.t")
    for _ in range(10):
        budget.warn(logger, "refused host", "host")
    assert budget.warn(logger, "refused write", "write") is True
    assert warnings(caplog)[-1] == "write"
