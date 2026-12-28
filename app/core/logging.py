"""Logging setup: stderr, the rotating server log and one file per run."""

# Standard library
import logging
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

FORMAT = "[%(asctime)s] %(levelname)-7s %(name)s%(run)s: %(message)s"
DATE_FORMAT = "%Y-%m-%dT%H:%M:%S%z"
SERVER_LOG = "server.log"
SERVER_LOG_BYTES, SERVER_LOG_BACKUPS = 10 * 1024 * 1024, 5
RUN_LOG_BYTES, RUN_LOG_BACKUPS = 50 * 1024 * 1024, 1

current_run: ContextVar[int | None] = ContextVar("current_run", default=None)

# A gallery title or server message with a line break would otherwise forge a log line.
_ESCAPES = {code: f"\\x{code:02x}" for code in (*range(0x20), 0x7F, 0x85) if code != 0x09}
_ESCAPES |= {0x0A: "\\n", 0x0D: "\\r", 0x2028: "\\u2028", 0x2029: "\\u2029"}


class _Formatter(logging.Formatter):
    """Local time with its offset, ` run=N` inside a run, control characters escaped."""

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        return datetime.fromtimestamp(record.created).astimezone().strftime(DATE_FORMAT)

    def formatMessage(self, record: logging.LogRecord) -> str:
        run = current_run.get()
        record.run = "" if run is None else f" run={run}"
        return super().formatMessage(record).translate(_ESCAPES)


def configure_logging(debug: bool = False, log_dir: Path | None = None) -> None:
    """Log to stderr, and to log_dir/server.log when given, at INFO or DEBUG.

    Raises OSError, with the handlers left as they were, when log_dir cannot be written.
    httpx and httpcore stay at WARNING even in debug, so request-level detail from
    the libraries never reaches the log next to a request that carries the API key.
    """
    handlers: list[logging.Handler] = []
    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        path = log_dir / SERVER_LOG
        path.open("a", encoding="utf-8").close()
        handlers.append(
            RotatingFileHandler(
                path,
                maxBytes=SERVER_LOG_BYTES,
                backupCount=SERVER_LOG_BACKUPS,
                encoding="utf-8",
                delay=True,
            )
        )
    # A windowed .exe has no console, and sys.stderr is None there.
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler())
    formatter = _Formatter(FORMAT)
    for handler in handlers:
        handler.setFormatter(formatter)
    logging.basicConfig(
        level=logging.DEBUG if debug else logging.INFO, handlers=handlers, force=True
    )
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)


@contextmanager
def run_logging(run_id: int, log_dir: Path) -> Iterator[None]:
    """Mark this context as run run_id and copy its lines to log_dir/runs/{run_id}.log.

    Only lines logged in this context, or in a copy of it, reach the run's file. Raises
    OSError when the runs folder cannot be created.
    """
    folder = log_dir / "runs"
    folder.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(
        folder / f"{run_id}.log",
        maxBytes=RUN_LOG_BYTES,
        backupCount=RUN_LOG_BACKUPS,
        encoding="utf-8",
        delay=True,
    )
    handler.setFormatter(_Formatter(FORMAT))
    handler.addFilter(lambda _record: current_run.get() == run_id)
    token = current_run.set(run_id)
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        yield
    finally:
        root.removeHandler(handler)
        handler.close()
        current_run.reset(token)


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

    Values go in as logging arguments, never into the format string. error_type replaces
    the class name when the error wraps a more telling cause. exc_info adds the traceback
    of the exception being handled.
    """
    names = "".join(f" {key}=%s" for key in fields)
    logger.log(
        level,
        event.replace("%", "%%") + names + " error_type=%s error=%s%s",
        *fields.values(),
        error_type or type(error).__name__,
        error,
        suffix,
        exc_info=exc_info or None,
    )
