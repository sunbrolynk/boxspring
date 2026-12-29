"""Warning budgets: a flood of one kind of warning cannot rotate the real events out of a log.

One window per kind for the whole process, never per client, so the memory stays bounded.
"""

# Standard library
import logging
import threading
import time
from collections.abc import Callable

BUDGET_LINES = 10
BUDGET_WINDOW_SECONDS = 600.0


class _Window:
    def __init__(self, start: float) -> None:
        self.start = start
        self.logged = 0
        self.suppressed = 0


class WarningBudget:
    """At most BUDGET_LINES warnings per kind per window; on the next window one line says
    how many were left out."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._windows: dict[str, _Window] = {}

    def warn(self, logger: logging.Logger, kind: str, message: str, *args: object) -> bool:
        """Log message as a WARNING unless kind's budget is spent; True when it was logged."""
        now = self._clock()
        with self._lock:
            window = self._windows.get(kind)
            suppressed = 0
            if window is None or now - window.start >= BUDGET_WINDOW_SECONDS:
                suppressed = 0 if window is None else window.suppressed
                window = self._windows[kind] = _Window(now)
            allowed = window.logged < BUDGET_LINES
            if allowed:
                window.logged += 1
            else:
                window.suppressed += 1
        if suppressed:
            logger.warning("suppressed %d %s warnings", suppressed, kind)
        if allowed:
            logger.warning(message, *args)
        return allowed


_budget = WarningBudget()


def budgeted(logger: logging.Logger, kind: str, message: str, *args: object) -> bool:
    """WarningBudget.warn on the process-wide budget."""
    return _budget.warn(logger, kind, message, *args)
