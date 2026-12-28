"""The one error for a run asked to stop, raised between galleries or between pages."""


class RunCancelledError(Exception):
    """The run was asked to stop; work already under way finished first."""
