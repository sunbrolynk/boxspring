"""The one error for a run asked to stop, raised between galleries or between pages."""

# Standard library
import threading


class RunCancelledError(Exception):
    """The run was asked to stop; work already under way finished first."""


def raise_if_stopped(stop: threading.Event | None, message: str) -> None:
    """RunCancelledError with message when stop is set; nothing without a stop event."""
    if stop is not None and stop.is_set():
        raise RunCancelledError(message)
