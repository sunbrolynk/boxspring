"""The SQLite engine: WAL, synchronous NORMAL and a single connection, so one writer."""

# Standard library
import logging
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

# Third party
from sqlalchemy import URL, Connection, Engine, create_engine, event

# Internal
from app.core.logging import SLOW_DB_WRITE_SECONDS

log = logging.getLogger(__name__)


def _on_connect(dbapi_connection: sqlite3.Connection, _record: Any) -> None:
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA synchronous=NORMAL")
    # Another process (the CLI beside the server) may hold the write lock for a moment.
    cursor.execute("PRAGMA busy_timeout=30000")
    cursor.close()


def _on_begin(connection: Connection) -> None:
    # An explicit BEGIN also wraps DDL, so the baseline migration is all or nothing.
    # IMMEDIATE takes the write lock up front: a deferred read-then-write in WAL fails with
    # SQLITE_BUSY_SNAPSHOT instead of waiting out busy_timeout.
    immediate = connection.get_execution_options().get("immediate", False)
    connection.exec_driver_sql("BEGIN IMMEDIATE" if immediate else "BEGIN")


def make_engine(path: Path) -> Engine:
    """Open the database at path. Foreign keys stay off, as in the Rust writes."""
    # URL.create keeps the path literal; a "sqlite:///" string would parse "?" and "%XX" in it.
    url = URL.create("sqlite", database=str(path))
    # hide_parameters: a failed write's error text would otherwise carry its values, the API
    # key among them, into logs and tracebacks.
    engine = create_engine(url, pool_size=1, max_overflow=0, hide_parameters=True)
    event.listen(engine, "connect", _on_connect)
    event.listen(engine, "begin", _on_begin)
    return engine


@contextmanager
def write(engine: Engine) -> Iterator[Connection]:
    """A transaction that holds the write lock from its start; commits on success.

    One held longer than SLOW_DB_WRITE_SECONDS logs a warning: every other writer waited.
    """
    started = time.monotonic()
    try:
        with engine.connect().execution_options(immediate=True) as connection, connection.begin():
            yield connection
    finally:
        seconds = time.monotonic() - started
        if seconds > SLOW_DB_WRITE_SECONDS:
            log.warning("database write slow duration_ms=%d", seconds * 1000)
