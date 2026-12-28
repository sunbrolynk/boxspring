# Standard library
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

# Third party
import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext

# Internal
from app.db.adopt import BASELINE_REVISION, _alembic_config, prepare_database
from app.db.app_models import AppBase
from app.db.models import Base
from app.db.rust_schema import TABLE_NAMES
from app.db.session import make_engine
from tests.conftest import build_rust_db, rows

RUST_TABLES = ("_sqlx_migrations", *TABLE_NAMES)
BOOKKEEPING = {"alembic_version", "sqlite_sequence"}
PRAGMAS = ("table_info", "index_list", "foreign_key_list")


def rust_state(path: Path) -> dict[str, Any]:
    """Everything Rust reads or could notice about its own tables, triggers and indexes included."""
    with closing(sqlite3.connect(path)) as conn:
        return {
            table: {
                "sql": conn.execute(
                    "SELECT type, name, sql FROM sqlite_master WHERE tbl_name = ? ORDER BY name",
                    (table,),
                ).fetchall(),
                "rows": conn.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall(),
                **{
                    pragma: conn.execute(f"SELECT * FROM pragma_{pragma}(?)", (table,)).fetchall()
                    for pragma in PRAGMAS
                },
            }
            for table in RUST_TABLES
        }


def table_names(path: Path) -> set[str]:
    return {name for (name,) in rows(path, "SELECT name FROM sqlite_master WHERE type = 'table'")}


def upgrade(path: Path, revision: str) -> None:
    engine = make_engine(path)
    try:
        with engine.begin() as connection:
            command.upgrade(_alembic_config(connection), revision)
    finally:
        engine.dispose()


def test_a_populated_rust_db_upgraded_to_head_keeps_its_tables_rows_and_one_sqlx_row(
    tmp_path: Path,
) -> None:
    path = build_rust_db(tmp_path / "db.sqlite")
    reference = build_rust_db(tmp_path / "reference.sqlite")
    assert rows(path, "SELECT count(*) FROM Hentai") == [(3,)]
    prepare_database(path).dispose()
    assert rust_state(path) == rust_state(reference)
    assert len(rows(path, "SELECT * FROM _sqlx_migrations")) == 1
    assert {"app_setting", "app_run", "app_run_item"} <= table_names(path)


def test_the_rust_state_comparison_notices_an_index_on_a_rust_table(tmp_path: Path) -> None:
    # The check above only counts if an extra index, the likeliest slip in a migration, breaks it.
    path = build_rust_db(tmp_path / "db.sqlite")
    reference = build_rust_db(tmp_path / "reference.sqlite")
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE INDEX ix_hentai_media ON Hentai (media_id)")
    assert rust_state(path) != rust_state(reference)


def test_upgrading_from_0001_to_0002_keeps_every_rust_row(tmp_path: Path) -> None:
    path = tmp_path / "db.sqlite"
    upgrade(path, BASELINE_REVISION)
    rust = build_rust_db(tmp_path / "rust.sqlite")
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("ATTACH DATABASE ? AS rust", (str(rust),))
        for table in TABLE_NAMES:
            conn.execute(f"INSERT INTO {table} SELECT * FROM rust.{table}")
    before = rust_state(path)
    assert app_tables(path) == set()
    upgrade(path, "head")
    assert rust_state(path) == before
    assert rows(path, "SELECT version_num FROM alembic_version") == [("0002",)]
    assert app_tables(path) == {"app_setting", "app_run", "app_run_item"}


def app_tables(path: Path) -> set[str]:
    return {name for name in table_names(path) if name.startswith("app_")}


def test_every_table_beside_the_rust_set_and_bookkeeping_is_named_app(tmp_path: Path) -> None:
    path = tmp_path / "db.sqlite"
    prepare_database(path).dispose()
    others = table_names(path) - set(RUST_TABLES) - BOOKKEEPING
    assert others and all(name.startswith("app_") for name in others)
    indexes = rows(path, "SELECT name, tbl_name FROM sqlite_master WHERE type = 'index'")
    assert all(table.startswith("app_") for _name, table in indexes if _name.startswith("ix_"))
    assert rows(path, "SELECT count(*) FROM sqlite_master WHERE type = 'trigger'") == [(0,)]


def test_the_migration_creates_exactly_what_the_app_models_declare(tmp_path: Path) -> None:
    path = tmp_path / "db.sqlite"
    engine = prepare_database(path)
    try:
        with engine.connect() as connection:
            context = MigrationContext.configure(
                connection,
                opts={
                    "include_name": lambda name, kind, _parent: (
                        kind != "table" or name not in BOOKKEEPING | {"_sqlx_migrations"}
                    )
                },
            )
            both = [Base.metadata, AppBase.metadata]
            assert compare_metadata(context, both) == []  # type: ignore[arg-type]
            assert set(AppBase.metadata.tables).isdisjoint(Base.metadata.tables)
    finally:
        engine.dispose()


def test_downgrading_below_0002_raises_and_leaves_the_app_tables(tmp_path: Path) -> None:
    path = tmp_path / "db.sqlite"
    prepare_database(path).dispose()
    engine = make_engine(path)
    try:
        with pytest.raises(NotImplementedError, match="no way back"):
            with engine.begin() as connection:
                command.downgrade(_alembic_config(connection), BASELINE_REVISION)
    finally:
        engine.dispose()
    assert app_tables(path) == {"app_setting", "app_run", "app_run_item"}
    assert rows(path, "SELECT version_num FROM alembic_version") == [("0002",)]
