"""Where lines go: stderr, the rotating server.log, the daily security.log and one file per run."""

# Standard library
import logging
import os
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from logging.handlers import BaseRotatingHandler, RotatingFileHandler
from pathlib import Path

# Internal
from app.core.logging.context import ContextFilter, current_run
from app.core.logging.format import LineFormatter, local_time, log_zone

SERVER_LOG = "server.log"
SECURITY_LOG = "security.log"
SECURITY_LOGGER = "app.auth"
SERVER_LOG_BYTES, SERVER_LOG_BACKUPS = 10 * 1024 * 1024, 5
RUN_LOG_BYTES, RUN_LOG_BACKUPS = 50 * 1024 * 1024, 1

_rotation = (SERVER_LOG_BYTES, SERVER_LOG_BACKUPS)
_server_handler: RotatingFileHandler | None = None


def prepared[H: logging.Handler](handler: H) -> H:
    """handler with the one line format and the context keys; every handler goes through it."""
    handler.setFormatter(LineFormatter())
    handler.addFilter(ContextFilter())
    return handler


def set_rotation(max_bytes: int, backups: int) -> None:
    """Rotate server.log at max_bytes keeping backups old files, from the next line on."""
    global _rotation
    _rotation = (max_bytes, backups)
    if _server_handler is not None:
        _server_handler.maxBytes, _server_handler.backupCount = _rotation


@contextmanager
def server_log_lock() -> Iterator[None]:
    """Hold server.log's handler lock for the block, so it cannot rotate meanwhile."""
    handler = _server_handler
    if handler is None:
        yield
        return
    handler.acquire()
    try:
        yield
    finally:
        handler.release()


def _day_of(timestamp: float) -> tuple[str, float]:
    """The date at timestamp in the log zone and when the next day starts there."""
    now = local_time(timestamp)
    # Through the zone itself, not now's offset: that changes on a DST day, and a midnight the
    # change skips resolves to the first instant of the next day.
    midnight = datetime.combine(now.date() + timedelta(days=1), datetime.min.time(), log_zone())
    return now.date().isoformat(), midnight.timestamp()


class DailyFileHandler(BaseRotatingHandler):
    """Rolls over at midnight in the log zone into `{name}.YYYY-MM-DD`, named by the day it
    holds."""

    def __init__(self, path: Path) -> None:
        super().__init__(path, "a", encoding="utf-8", delay=True)
        # A file left by an earlier start belongs to the day it was last written.
        self.started = path.stat().st_mtime if path.exists() else time.time()
        self._count_days()

    def _count_days(self) -> None:
        self.zone = log_zone()
        self.day, self.next_day = _day_of(self.started)

    def shouldRollover(self, record: logging.LogRecord) -> bool:
        # A stored zone is applied after this handler exists, and can change while it runs;
        # the day and its midnight follow it.
        if self.zone is not log_zone():
            self._count_days()
        return record.created >= self.next_day

    def doRollover(self) -> None:
        if self.stream:
            self.stream.close()
            self.stream = None
        target = f"{self.baseFilename}.{self.day}"
        if os.path.exists(self.baseFilename) and not os.path.exists(target):
            self.rotate(self.baseFilename, target)
        self.started = time.time()
        self._count_days()


def _is_security(record: logging.LogRecord) -> bool:
    return record.name == SECURITY_LOGGER or record.name.startswith(SECURITY_LOGGER + ".")


def configure_logging(debug: bool = False, log_dir: Path | None = None) -> None:
    """Log to stderr, and to log_dir/server.log and log_dir/security.log when given.

    Raises OSError, with the handlers left as they were, when log_dir cannot be written.
    httpx and httpcore stay at WARNING even in debug, so request-level detail from
    the libraries never reaches the log next to a request that carries the API key.
    """
    global _server_handler
    handlers: list[logging.Handler] = []
    server = None
    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        for name in (SERVER_LOG, SECURITY_LOG):
            (log_dir / name).open("a", encoding="utf-8").close()
        max_bytes, backups = _rotation
        server = RotatingFileHandler(
            log_dir / SERVER_LOG,
            maxBytes=max_bytes,
            backupCount=backups,
            encoding="utf-8",
            delay=True,
        )
        security = DailyFileHandler(log_dir / SECURITY_LOG)
        security.addFilter(_is_security)
        handlers += [server, security]
    # A windowed .exe has no console, and sys.stderr is None there.
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler())
    for handler in handlers:
        prepared(handler)
    logging.basicConfig(
        level=logging.DEBUG if debug else logging.INFO, handlers=handlers, force=True
    )
    _server_handler = server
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
    handler = prepared(
        RotatingFileHandler(
            folder / f"{run_id}.log",
            maxBytes=RUN_LOG_BYTES,
            backupCount=RUN_LOG_BACKUPS,
            encoding="utf-8",
            delay=True,
        )
    )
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
