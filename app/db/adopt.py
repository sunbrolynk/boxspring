"""Open the database: create it, upgrade it, or adopt an existing Rust one.

A Rust database is adopted only when it is exactly the Rust 3.0.0 schema with a clean
sqlx history; anything else is refused with the file untouched, because stamping a drifted schema
would hide the drift from every later migration.
"""

# Standard library
import logging
import os
import sqlite3
import stat
from contextlib import ExitStack, closing
from pathlib import Path
from typing import Literal

# Third party
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, Engine

# Internal
from app.core.instance import InstanceLockedError, instance_lock
from app.core.logging import log_failure
from app.db.rust_schema import (
    SQLX_CHECKSUM,
    SQLX_DESCRIPTION,
    SQLX_VERSION,
    TABLE_NAMES,
    TABLES_DDL,
)
from app.db.session import make_engine

log = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"
BASELINE_REVISION = "0001"
DbState = Literal["fresh", "alembic", "current", "rust"]
Pragma = Literal["table_info", "foreign_key_list"]
_PRAGMA_QUERIES: dict[Pragma, str] = {
    "table_info": "SELECT * FROM pragma_table_info(?)",
    "foreign_key_list": "SELECT * FROM pragma_foreign_key_list(?)",
}


class DatabaseError(Exception):
    """The database cannot be opened, adopted or upgraded."""


def _alembic_config(connection: Connection) -> Config:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    config.attributes["connection"] = connection
    return config


def _scripts() -> ScriptDirectory:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    return ScriptDirectory.from_config(config)


def _pragma(conn: sqlite3.Connection, pragma: Pragma, table: str) -> list[tuple[object, ...]]:
    return conn.execute(_PRAGMA_QUERIES[pragma], (table,)).fetchall()


def _rust_mismatch(conn: sqlite3.Connection, tables: set[str]) -> str | None:
    """Say why conn is not an untouched Rust 3.0.0 database, or None when it is one."""
    if tables != {"_sqlx_migrations", *TABLE_NAMES}:
        return f"it has tables {sorted(tables)}, not the Rust set"
    history = conn.execute(
        "SELECT version, description, success, checksum FROM _sqlx_migrations"
    ).fetchall()
    if history != [(SQLX_VERSION, SQLX_DESCRIPTION, 1, SQLX_CHECKSUM)]:
        return "its _sqlx_migrations history is not exactly the Rust 3.0.0 migration"
    with closing(sqlite3.connect(":memory:")) as expected:
        for ddl in TABLES_DDL:
            expected.execute(ddl)
        for table in TABLE_NAMES:
            for pragma in _PRAGMA_QUERIES:
                if _pragma(conn, pragma, table) != _pragma(expected, pragma, table):
                    return f"table {table} differs from the Rust schema"
    return None


def inspect_database(path: Path) -> DbState:
    """Classify the file at path without writing to it; raise if it cannot be adopted.

    "current" is an Alembic database already at this build's head; "alembic" is one behind it.

    A revision this build does not know is refused too: an older build would open a newer
    database without the logins the newer one added.

    The read-only open can still create -shm and -wal sidecars beside a WAL database.
    """
    if not path.exists() or path.stat().st_size == 0:
        return "fresh"
    try:
        with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as conn:
            tables = {
                name
                for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            if "alembic_version" in tables:
                stamped = {
                    row for (row,) in conn.execute("SELECT version_num FROM alembic_version")
                }
                scripts = _scripts()
                unknown = stamped - {script.revision for script in scripts.walk_revisions()}
                if not unknown:
                    return "current" if stamped == {scripts.get_current_head()} else "alembic"
                problem: str | None = (
                    f"it was upgraded by a newer version of this app (revision "
                    f"{', '.join(sorted(map(str, unknown)))}); use that version or newer"
                )
            elif not tables:
                return "fresh"
            else:
                problem = _rust_mismatch(conn, tables)
    except sqlite3.Error as error:
        raise DatabaseError(f"{path} could not be read as SQLite: {error}") from error
    if problem:
        raise DatabaseError(
            f"{path} is not a database this app can adopt: {problem}. "
            "The database file was left untouched."
        )
    return "rust"


def prepare_database(path: Path) -> Engine:
    """Return an engine for path after creating, adopting or upgrading the schema."""
    log.info("database prepare start path=%s", path)
    try:
        state = inspect_database(path)
        path.parent.mkdir(parents=True, exist_ok=True)
    except (DatabaseError, OSError) as error:
        log_failure(log, "database prepare failed", error, path=path)
        if isinstance(error, DatabaseError):
            raise
        raise DatabaseError(f"{path} could not be prepared: {error}") from error
    engine = make_engine(path)
    try:
        with engine.begin() as connection:
            config = _alembic_config(connection)
            if state == "rust":
                command.stamp(config, BASELINE_REVISION)
            command.upgrade(config, "head")
    except Exception as error:
        engine.dispose()
        log_failure(log, "database prepare failed", error, path=path, state=state)
        raise DatabaseError(f"{path} could not be prepared: {error}") from error
    log.info("database prepare done path=%s state=%s", path, state)
    protect_database(path)
    return engine


def prepare_unlocked(path: Path, *, change: bool) -> Engine:
    """prepare_database for a process without the instance lock, which may share the database
    with a running server.

    A database already at this build's head opens as it is. Any other is created or upgraded only
    when change is true and the instance lock is free, held for the change; otherwise it is
    refused with DatabaseError and left untouched.
    """
    if inspect_database(path) == "current":
        return prepare_database(path)
    if not change:
        raise DatabaseError(
            f"{path} is missing or not at this version's schema; it was left as it is"
        )
    with ExitStack() as stack:
        try:
            stack.enter_context(instance_lock(path))
        except InstanceLockedError:
            raise DatabaseError(
                f"{path} needs its schema created or upgraded, and another Boxspring is using "
                "it, likely a different version; stop it, or run this command with the version "
                "it runs"
            ) from None
        return prepare_database(path)


def protect_database(path: Path) -> None:
    """Make the database and its -wal and -shm files owner-only.

    The database holds the nhentai API key; SQLite gives -wal and -shm the database file's
    permissions. Permissions are only ever narrowed, and a file that cannot be changed is a
    warning, not a failure. POSIX only: Windows has no mode bits, and its files inherit the
    folder's access list.
    """
    if os.name != "posix":
        return
    for file in (path, Path(f"{path}-wal"), Path(f"{path}-shm")):
        try:
            mode = stat.S_IMODE(file.stat().st_mode)
            if mode & 0o077:
                os.chmod(file, mode & 0o600)
                log.info("database file made owner-only path=%s", file)
        except FileNotFoundError:
            continue
        except OSError as error:
            log_failure(
                log, "database file not made owner-only", error, level=logging.WARNING, path=file
            )
