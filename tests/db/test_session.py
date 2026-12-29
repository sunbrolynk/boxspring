# Standard library
import importlib
import logging
import sqlite3
import threading
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

# Third party
import pytest
from sqlalchemy import Connection, text

# Internal
from app.db.session import make_engine, write
from tests.conftest import rows


def test_connections_use_wal_normal_sync_and_foreign_keys_off(tmp_path: Path) -> None:
    path = tmp_path / "db.sqlite"
    with closing(sqlite3.connect(path)) as plain:
        assert plain.execute("PRAGMA journal_mode").fetchone() == ("delete",)
    engine = make_engine(path)
    try:
        with engine.connect() as connection:
            pragma = connection.exec_driver_sql
            assert pragma("PRAGMA journal_mode").scalar() == "wal"
            assert pragma("PRAGMA synchronous").scalar() == 1  # NORMAL
            assert pragma("PRAGMA foreign_keys").scalar() == 0
    finally:
        engine.dispose()
    assert rows(path, "PRAGMA journal_mode") == [("wal",)]


def test_one_connection_only_so_a_second_checkout_waits_for_the_first(tmp_path: Path) -> None:
    engine = make_engine(tmp_path / "db.sqlite")
    second: list[Connection] = []
    try:
        first = engine.connect()
        waiter = threading.Thread(target=lambda: second.append(engine.connect()), daemon=True)
        waiter.start()
        waiter.join(timeout=0.5)
        assert waiter.is_alive() and second == []  # no second connection while one is out
        first.close()
        waiter.join(timeout=5)
        assert not waiter.is_alive() and len(second) == 1
        second[0].close()
    finally:
        engine.dispose()


def test_ddl_in_a_failed_transaction_is_rolled_back(tmp_path: Path) -> None:
    path = tmp_path / "db.sqlite"
    engine = make_engine(path)
    try:
        with pytest.raises(RuntimeError), engine.begin() as connection:
            connection.execute(text("CREATE TABLE t (x INTEGER)"))
            raise RuntimeError("abort")
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE kept (x INTEGER)"))
    finally:
        engine.dispose()
    assert rows(path, "SELECT name FROM sqlite_master WHERE type = 'table'") == [("kept",)]


def test_every_connection_waits_30_seconds_for_a_busy_database(tmp_path: Path) -> None:
    engine = make_engine(tmp_path / "db.sqlite")
    try:
        with engine.connect() as connection:
            assert connection.exec_driver_sql("PRAGMA busy_timeout").scalar() == 30000
    finally:
        engine.dispose()


def test_two_writers_that_read_first_both_commit_the_second_after_the_first(
    tmp_path: Path,
) -> None:
    # Two engines are two connections, as the server and a command line beside it would be.
    path = tmp_path / "db.sqlite"
    with closing(sqlite3.connect(path)) as setup, setup:
        setup.execute("PRAGMA journal_mode=WAL")
        setup.execute("CREATE TABLE t (n INTEGER, writer TEXT)")
    first, second = make_engine(path), make_engine(path)
    a_read, b_done = threading.Event(), threading.Event()
    errors: list[BaseException] = []

    def writer_a() -> None:
        try:
            with write(first) as connection:
                count = connection.execute(text("SELECT count(*) FROM t")).scalar_one()
                a_read.set()
                # B cannot commit while A holds the write lock; a deferred BEGIN would let it.
                b_done.wait(timeout=1)
                connection.execute(text("INSERT INTO t VALUES (:n, 'a')"), {"n": count})
        except BaseException as error:
            errors.append(error)
            a_read.set()

    def writer_b() -> None:
        try:
            assert a_read.wait(timeout=5)
            with write(second) as connection:
                count = connection.execute(text("SELECT count(*) FROM t")).scalar_one()
                connection.execute(text("INSERT INTO t VALUES (:n, 'b')"), {"n": count})
            b_done.set()
        except BaseException as error:
            errors.append(error)

    threads = [threading.Thread(target=writer_a), threading.Thread(target=writer_b)]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=40)
    finally:
        first.dispose()
        second.dispose()
    assert errors == []
    assert rows(path, "SELECT n, writer FROM t ORDER BY rowid") == [(0, "a"), (1, "b")]


def test_a_plain_transaction_still_begins_deferred(tmp_path: Path) -> None:
    # Only write() takes the write lock up front; a reader never blocks a writer elsewhere.
    path = tmp_path / "db.sqlite"
    engine, other = make_engine(path), make_engine(path)
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE t (n INTEGER)"))
        with engine.begin() as reader:
            reader.execute(text("SELECT count(*) FROM t")).scalar_one()
            with write(other) as writer:
                writer.execute(text("INSERT INTO t VALUES (1)"))
    finally:
        engine.dispose()
        other.dispose()
    assert rows(path, "SELECT n FROM t") == [(1,)]


session_module = importlib.import_module("app.db.session")


@pytest.mark.parametrize(("held", "warned"), [(1.0, False), (1.001, True)])
def test_only_a_write_held_over_a_second_warns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    held: float,
    warned: bool,
) -> None:
    readings = iter([0.0, held])
    monkeypatch.setattr(session_module, "time", SimpleNamespace(monotonic=lambda: next(readings)))
    engine = make_engine(tmp_path / "db.sqlite")
    try:
        with write(engine) as connection:
            connection.execute(text("CREATE TABLE t (x INTEGER)"))
    finally:
        engine.dispose()
    slow = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert [m.startswith("database write slow duration_ms=100") for m in slow] == (
        [True] if warned else []
    )
