# Standard library
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

# Third party
import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext

# Internal
from app.core.logging import set_zone
from app.db.adopt import BASELINE_REVISION, _alembic_config, prepare_database
from app.db.app_models import AppBase, as_text, utc_now
from app.db.models import Base
from app.db.rust_schema import TABLE_NAMES
from app.db.session import make_engine
from app.services.auth.accounts import username_key
from tests.conftest import build_rust_db, rows, upgrade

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


def test_a_populated_rust_db_upgraded_to_head_keeps_its_tables_rows_and_one_sqlx_row(
    tmp_path: Path,
) -> None:
    path = build_rust_db(tmp_path / "db.sqlite")
    reference = build_rust_db(tmp_path / "reference.sqlite")
    assert rows(path, "SELECT count(*) FROM Hentai") == [(3,)]
    prepare_database(path).dispose()
    assert rust_state(path) == rust_state(reference)
    assert len(rows(path, "SELECT * FROM _sqlx_migrations")) == 1
    assert {"app_setting", "app_run", "app_run_item", "app_library_item"} <= table_names(path)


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
    upgrade(path, "0002")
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


def test_downgrading_from_head_raises_and_leaves_the_app_tables(tmp_path: Path) -> None:
    path = tmp_path / "db.sqlite"
    prepare_database(path).dispose()
    engine = make_engine(path)
    try:
        with pytest.raises(NotImplementedError, match="no way back"):
            with engine.begin() as connection:
                command.downgrade(_alembic_config(connection), BASELINE_REVISION)
    finally:
        engine.dispose()
    assert app_tables(path) == {
        "app_setting",
        "app_run",
        "app_run_item",
        "app_user",
        "app_token",
        "app_recovery_code",
        "app_library_item",
    }
    assert rows(path, "SELECT version_num FROM alembic_version") == [("0005",)]


APP_ROWS = {
    "app_setting": "SELECT * FROM app_setting ORDER BY key",
    "app_run": "SELECT * FROM app_run ORDER BY id",
    "app_run_item": "SELECT * FROM app_run_item ORDER BY run_id, gallery_id",
}


def test_upgrading_from_0002_to_0003_keeps_the_rust_state_and_every_app_row(
    tmp_path: Path,
) -> None:
    path = tmp_path / "db.sqlite"
    upgrade(path, BASELINE_REVISION)
    rust = build_rust_db(tmp_path / "rust.sqlite")
    upgrade(path, "0002")
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("ATTACH DATABASE ? AS rust", (str(rust),))
        for table in TABLE_NAMES:
            conn.execute(f"INSERT INTO {table} SELECT * FROM rust.{table}")
        conn.execute("INSERT INTO app_setting (key, value, updated_at) VALUES ('X', '1', 't')")
        conn.execute(
            "INSERT INTO app_run (trigger, kind, status, options_json, source_json, ids_total, "
            "saved, skipped, not_found, failed, truncated, queued_at) "
            "VALUES ('cli', 'download', 'succeeded', '{}', '{}', 1, 1, 0, 0, 0, 0, 't')"
        )
        conn.execute(
            "INSERT INTO app_run_item (run_id, gallery_id, position, status) "
            "VALUES (1, 300000, 0, 'saved')"
        )
    rust_before = rust_state(path)
    app_before = {table: rows(path, query) for table, query in APP_ROWS.items()}
    assert all(app_before.values())
    upgrade(path, "0003")
    assert rust_state(path) == rust_before
    assert {table: rows(path, query) for table, query in APP_ROWS.items()} == app_before
    assert rows(path, "SELECT version_num FROM alembic_version") == [("0003",)]
    assert {"app_user", "app_token"} <= app_tables(path)
    assert rows(path, "SELECT count(*) FROM app_user") == [(0,)]


AUTH_ROWS = {
    "app_user": "SELECT id, username, username_key, password_hash, role, password_changed_at, "
    "created_at, updated_at FROM app_user ORDER BY id",
    "app_token": "SELECT * FROM app_token ORDER BY id",
}


def test_upgrading_from_0003_to_0004_keeps_every_row_and_leaves_two_factor_off(
    tmp_path: Path,
) -> None:
    path = tmp_path / "db.sqlite"
    upgrade(path, BASELINE_REVISION)
    rust = build_rust_db(tmp_path / "rust.sqlite")
    upgrade(path, "0003")
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("ATTACH DATABASE ? AS rust", (str(rust),))
        for table in TABLE_NAMES:
            conn.execute(f"INSERT INTO {table} SELECT * FROM rust.{table}")
        conn.execute("INSERT INTO app_setting (key, value, updated_at) VALUES ('X', '1', 't')")
        conn.execute(
            "INSERT INTO app_user (username, username_key, password_hash, password_changed_at, "
            "created_at, updated_at) VALUES ('Owner', 'owner', 'h', 't', 't', 't')"
        )
        conn.execute(
            "INSERT INTO app_token (user_id, kind, scope, token_hash, created_at, remember) "
            "VALUES (1, 'session', 'admin', ?, 't', 0)",
            ("a" * 64,),
        )
    rust_before = rust_state(path)
    app_before = {table: rows(path, query) for table, query in {**APP_ROWS, **AUTH_ROWS}.items()}
    upgrade(path, "0004")
    assert rust_state(path) == rust_before
    assert {
        table: rows(path, query) for table, query in {**APP_ROWS, **AUTH_ROWS}.items()
    } == app_before
    assert rows(
        path,
        "SELECT totp_secret, totp_pending_secret, totp_last_step, totp_failures FROM app_user",
    ) == [(None, None, None, 0)]
    assert rows(path, "SELECT count(*) FROM app_recovery_code") == [(0,)]
    assert rows(path, "SELECT version_num FROM alembic_version") == [("0004",)]


def test_upgrading_from_0004_to_0005_keeps_every_row_and_starts_an_empty_library_index(
    tmp_path: Path,
) -> None:
    path = tmp_path / "db.sqlite"
    upgrade(path, BASELINE_REVISION)
    rust = build_rust_db(tmp_path / "rust.sqlite")
    upgrade(path, "0004")
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("ATTACH DATABASE ? AS rust", (str(rust),))
        for table in TABLE_NAMES:
            conn.execute(f"INSERT INTO {table} SELECT * FROM rust.{table}")
        conn.execute("INSERT INTO app_setting (key, value, updated_at) VALUES ('X', '1', 't')")
        conn.execute(
            "INSERT INTO app_user (username, username_key, password_hash, password_changed_at, "
            "created_at, updated_at, totp_secret) VALUES ('Owner', 'owner', 'h', 't', 't', 't', 'S')"
        )
        conn.execute(
            "INSERT INTO app_recovery_code (user_id, code_hash, created_at) VALUES (1, 'c', 't')"
        )
    every = {
        **APP_ROWS,
        **AUTH_ROWS,
        "app_user_totp": "SELECT id, totp_secret, totp_failures FROM app_user ORDER BY id",
        "app_recovery_code": "SELECT * FROM app_recovery_code ORDER BY id",
    }
    rust_before = rust_state(path)
    app_before = {table: rows(path, query) for table, query in every.items()}
    assert all(app_before[table] for table in ("app_setting", "app_user", "app_recovery_code"))
    upgrade(path, "0005")
    assert rust_state(path) == rust_before
    assert {table: rows(path, query) for table, query in every.items()} == app_before
    assert rows(path, "SELECT count(*) FROM app_library_item") == [(0,)]
    assert rows(path, "SELECT version_num FROM alembic_version") == [("0005",)]


def test_two_rows_for_one_gallery_cannot_both_exist_in_the_library_index(tmp_path: Path) -> None:
    path = tmp_path / "db.sqlite"
    prepare_database(path).dispose()
    insert = (
        "INSERT INTO app_library_item (gallery_id, relpath, bytes, mtime_ns, saved_at) "
        "VALUES (300000, ?, 1, 1, 't')"
    )
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(insert, ("300000 a.cbz",))
    with closing(sqlite3.connect(path)) as conn:
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"), conn:
            conn.execute(insert, ("300000 b.cbz",))


def test_two_recovery_codes_with_the_same_hash_cannot_both_exist(tmp_path: Path) -> None:
    path = tmp_path / "db.sqlite"
    prepare_database(path).dispose()
    insert = "INSERT INTO app_recovery_code (user_id, code_hash, created_at) VALUES (1, ?, 't')"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(insert, ("a" * 64,))
    with closing(sqlite3.connect(path)) as conn:
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"), conn:
            conn.execute(insert, ("a" * 64,))


def test_two_accounts_with_the_same_casefolded_name_cannot_both_exist(tmp_path: Path) -> None:
    path = tmp_path / "db.sqlite"
    prepare_database(path).dispose()
    insert = (
        "INSERT INTO app_user (username, username_key, password_hash, password_changed_at, "
        "created_at, updated_at) VALUES (?, ?, 'h', 't', 't', 't')"
    )
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(insert, ("Owner", username_key("Owner")))
        conn.execute(insert, ("Other", username_key("Other")))
    with closing(sqlite3.connect(path)) as conn:
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"), conn:
            conn.execute(insert, ("OWNER", username_key("OWNER")))
    assert rows(path, "SELECT username, role FROM app_user ORDER BY id") == [
        ("Owner", "admin"),
        ("Other", "admin"),
    ]


def test_two_tokens_with_the_same_secret_hash_cannot_both_exist(tmp_path: Path) -> None:
    path = tmp_path / "db.sqlite"
    prepare_database(path).dispose()
    insert = (
        "INSERT INTO app_token (user_id, kind, scope, token_hash, created_at, remember) "
        "VALUES (1, 'token', 'read', ?, 't', 0)"
    )
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(insert, ("a" * 64,))
    with closing(sqlite3.connect(path)) as conn:
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"), conn:
            conn.execute(insert, ("a" * 64,))


def test_stored_times_stay_utc_whatever_zone_the_log_lines_use() -> None:
    set_zone(ZoneInfo("America/New_York"))
    assert utc_now().endswith("+00:00")
    moment = datetime(2026, 1, 15, 7, tzinfo=ZoneInfo("America/New_York"))
    assert as_text(moment) == "2026-01-15T12:00:00+00:00"
    assert datetime.fromisoformat(utc_now()).tzinfo == UTC
