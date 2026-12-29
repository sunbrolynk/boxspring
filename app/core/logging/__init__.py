"""Logging: one line format for every handler, the context keys, operations and budgets."""

# Standard library
import logging

# Internal
from app.core.logging.budget import budgeted
from app.core.logging.context import (
    bound,
    current_actor,
    current_op,
    current_request,
    current_run,
    new_id,
)
from app.core.logging.format import (
    LEVELS,
    LINE_PATTERN,
    UNSAFE_CONTROLS,
    LevelName,
    local_time,
    redact,
    set_redacted_values,
    set_zone,
    utc_offset,
)
from app.core.logging.handlers import (
    SECURITY_LOG,
    SECURITY_LOGGER,
    SERVER_LOG,
    configure_logging,
    prepared,
    run_logging,
    server_log_lock,
    set_rotation,
)
from app.core.logging.operation import (
    SLOW_DB_WRITE_SECONDS,
    SLOW_GALLERY_SECONDS,
    SLOW_HTTP_WRITE_SECONDS,
    Op,
    elapsed_ms,
    fields_text,
    operation,
)

__all__ = [
    "LEVELS",
    "LINE_PATTERN",
    "SECURITY_LOG",
    "SECURITY_LOGGER",
    "SERVER_LOG",
    "SLOW_DB_WRITE_SECONDS",
    "SLOW_GALLERY_SECONDS",
    "SLOW_HTTP_WRITE_SECONDS",
    "UNSAFE_CONTROLS",
    "LevelName",
    "Op",
    "bound",
    "budgeted",
    "configure_logging",
    "current_actor",
    "current_op",
    "current_request",
    "current_run",
    "elapsed_ms",
    "fields_text",
    "local_time",
    "log_failure",
    "new_id",
    "operation",
    "prepared",
    "redact",
    "run_logging",
    "server_log_lock",
    "set_redacted_values",
    "set_rotation",
    "set_zone",
    "utc_offset",
]


def log_failure(
    logger: logging.Logger,
    event: str,
    error: BaseException,
    *,
    level: int = logging.ERROR,
    error_type: str | None = None,
    suffix: str = "",
    exc_info: bool = False,
    **fields: object,
) -> None:
    """Log `{event} {key}={value} ... error_type={class} error={error}{suffix}`.

    Values go in as logging arguments, never into the format string, quoted as fields_text
    quotes them. error_type replaces the class name when the error wraps a more telling cause.
    exc_info adds the traceback of the exception being handled.
    """
    names, values = fields_text(fields)
    logger.log(
        level,
        event.replace("%", "%%") + names + " error_type=%s error=%s%s",
        *values,
        error_type or type(error).__name__,
        error,
        suffix,
        exc_info=exc_info or None,
    )
