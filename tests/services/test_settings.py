# Standard library
import json
import logging
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

# Third party
import pytest
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

# Internal
from app.core.config import BOOTSTRAP_KEYS, ConfigError, SecretStr, load_settings
from app.db.adopt import prepare_database
from app.services.settings import STORED_KEYS, SettingLockedError, SettingsService
from tests.conftest import rows
from tests.support import settings_for

SENTINEL = "sentinel-key-6f1d2c9a"


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    engine = prepare_database(tmp_path / "db" / "db.sqlite")
    yield engine
    engine.dispose()


def stored(tmp_path: Path) -> dict[str, object]:
    found = rows(tmp_path / "db" / "db.sqlite", "SELECT key, value FROM app_setting")
    return {key: json.loads(value) for key, value in found}


def set_row(tmp_path: Path, key: str, value: str) -> None:
    with closing(sqlite3.connect(tmp_path / "db" / "db.sqlite")) as connection, connection:
        connection.execute("UPDATE app_setting SET value = ? WHERE key = ?", (value, key))


def test_the_first_start_stores_every_setting_except_the_bootstrap_ones(
    engine: Engine, tmp_path: Path
) -> None:
    loaded = settings_for(tmp_path, DOWNLOAD_WORKERS="3")
    SettingsService(engine, env={}).load(loaded)
    values = stored(tmp_path)
    assert set(values) == set(STORED_KEYS)
    assert set(values).isdisjoint(BOOTSTRAP_KEYS)
    assert values["DOWNLOAD_WORKERS"] == 3
    assert values["LIBRARY_PATH"] == str(tmp_path / "library")
    assert Path(str(values["LIBRARY_PATH"])).is_absolute()


def test_seeding_twice_keeps_the_first_value(engine: Engine, tmp_path: Path) -> None:
    SettingsService(engine, env={}).load(settings_for(tmp_path, DOWNLOAD_WORKERS="3"))
    again = SettingsService(engine, env={}).load(settings_for(tmp_path, DOWNLOAD_WORKERS="7"))
    assert again.download_workers == 3
    assert stored(tmp_path)["DOWNLOAD_WORKERS"] == 3


def test_a_key_missing_from_the_table_is_seeded_and_the_rest_kept(
    engine: Engine, tmp_path: Path
) -> None:
    SettingsService(engine, env={}).load(settings_for(tmp_path, DOWNLOAD_WORKERS="3"))
    with closing(sqlite3.connect(tmp_path / "db" / "db.sqlite")) as connection, connection:
        connection.execute("DELETE FROM app_setting WHERE key = 'HISTORY_KEEP_DAYS'")
    loaded = settings_for(tmp_path, DOWNLOAD_WORKERS="7", HISTORY_KEEP_DAYS="12")
    settings = SettingsService(engine, env={}).load(loaded)
    assert settings.history_keep_days == 12
    assert settings.download_workers == 3
    assert stored(tmp_path)["HISTORY_KEEP_DAYS"] == 12


def test_the_config_file_only_seeds(engine: Engine, tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    config.write_text("DOWNLOAD_WORKERS = 4\n", encoding="utf-8")
    env = {"DATABASE_PATH": str(tmp_path / "db" / "db.sqlite")}
    assert SettingsService(engine, env={}).load(load_settings(env, config)).download_workers == 4
    config.write_text("DOWNLOAD_WORKERS = 6\n", encoding="utf-8")
    assert SettingsService(engine, env={}).load(load_settings(env, config)).download_workers == 4
    assert config.read_text(encoding="utf-8") == "DOWNLOAD_WORKERS = 6\n"


def test_an_environment_variable_wins_warns_once_per_key_and_is_never_stored(
    engine: Engine, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    SettingsService(engine, env={}).load(settings_for(tmp_path, DOWNLOAD_WORKERS="3"))
    env = {"DOWNLOAD_WORKERS": "9", "LIBRARY_SPLIT": "100"}
    service = SettingsService(engine, env=env)
    caplog.clear()
    settings = service.load(settings_for(tmp_path, **env))
    assert (settings.download_workers, settings.library_split) == (9, 100)
    assert service.sources["DOWNLOAD_WORKERS"] == "env"
    assert service.sources["FILENAME_TITLE_TYPE"] == "stored"
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert sorted(warnings) == [
        f"setting {key} is set in the environment and overrides the stored value; "
        "change or unset it there"
        for key in ("DOWNLOAD_WORKERS", "LIBRARY_SPLIT")
    ]
    assert stored(tmp_path)["DOWNLOAD_WORKERS"] == 3
    assert stored(tmp_path)["LIBRARY_SPLIT"] == 0


def test_a_key_set_only_in_the_environment_is_never_written(engine: Engine, tmp_path: Path) -> None:
    env = {"NHENTAI_API_KEY": SENTINEL}
    settings = SettingsService(engine, env=env).load(settings_for(tmp_path, **env))
    assert settings.nhentai_api_key == SecretStr(SENTINEL)
    assert "NHENTAI_API_KEY" not in stored(tmp_path)
    assert SENTINEL.encode() not in (tmp_path / "db" / "db.sqlite").read_bytes()


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ('"many"', "DOWNLOAD_WORKERS must be a whole number from 1 to 16"),
        ("17", "DOWNLOAD_WORKERS must be a whole number from 1 to 16"),
        ("{not json", "stored setting DOWNLOAD_WORKERS is not valid JSON"),
        ("[" * 100_000, "stored setting DOWNLOAD_WORKERS is not valid JSON"),
    ],
)
def test_a_bad_stored_value_is_a_config_error_naming_the_key(
    engine: Engine, tmp_path: Path, value: str, message: str, caplog: pytest.LogCaptureFixture
) -> None:
    SettingsService(engine, env={}).load(settings_for(tmp_path))
    set_row(tmp_path, "DOWNLOAD_WORKERS", value)
    with pytest.raises(ConfigError) as refused:
        SettingsService(engine, env={}).load(settings_for(tmp_path))
    assert str(refused.value) == message
    assert "settings load failed" in caplog.text


def test_settings_are_unreadable_before_load(engine: Engine) -> None:
    with pytest.raises(RuntimeError, match="before load"):
        _ = SettingsService(engine, env={}).current


def test_the_api_key_is_stored_but_never_logged_or_shown(
    engine: Engine, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    service = SettingsService(engine, env={})
    service.load(settings_for(tmp_path, NHENTAI_API_KEY=SENTINEL))
    assert stored(tmp_path)["NHENTAI_API_KEY"] == SENTINEL
    public = service.public()
    assert public["nhentai_api_key_set"] is True
    assert "NHENTAI_API_KEY" not in public
    service.set_api_key(SENTINEL + "-2")
    service.set_api_key(None)
    assert service.public()["nhentai_api_key_set"] is False
    assert stored(tmp_path)["NHENTAI_API_KEY"] == ""
    assert SENTINEL not in caplog.text
    assert "settings changed keys=NHENTAI_API_KEY" in caplog.text


def test_an_update_is_all_or_nothing(engine: Engine, tmp_path: Path) -> None:
    service = SettingsService(engine, env={})
    service.load(settings_for(tmp_path))
    before = stored(tmp_path)
    with pytest.raises(ConfigError, match="LIBRARY_SPLIT"):
        service.update({"DOWNLOAD_WORKERS": 2, "LIBRARY_SPLIT": -1})
    assert stored(tmp_path) == before
    assert service.current.download_workers == 5
    settings = service.update({"DOWNLOAD_WORKERS": 2, "LIBRARY_SPLIT": 100})
    assert (settings.download_workers, settings.library_split) == (2, 100)
    assert (stored(tmp_path)["DOWNLOAD_WORKERS"], stored(tmp_path)["LIBRARY_SPLIT"]) == (2, 100)


def test_an_update_never_touches_a_setting_the_environment_holds(
    engine: Engine, tmp_path: Path
) -> None:
    env = {"DOWNLOAD_WORKERS": "9"}
    service = SettingsService(engine, env=env)
    service.load(settings_for(tmp_path, **env))
    with pytest.raises(SettingLockedError, match="DOWNLOAD_WORKERS is set in the environment"):
        service.update({"DOWNLOAD_WORKERS": 2})
    assert "DOWNLOAD_WORKERS" not in stored(tmp_path)
    service.update({"LIBRARY_SPLIT": 10})
    assert service.current.library_split == 10


def test_a_snapshot_taken_before_an_update_does_not_change(engine: Engine, tmp_path: Path) -> None:
    service = SettingsService(engine, env={})
    service.load(settings_for(tmp_path))
    snapshot = service.current
    service.update({"DOWNLOAD_WORKERS": 2})
    assert snapshot.download_workers == 5
    assert service.current.download_workers == 2


def test_setting_the_api_key_makes_the_database_owner_only_again(
    engine: Engine, tmp_path: Path
) -> None:
    service = SettingsService(engine, env={})
    service.load(settings_for(tmp_path))
    database = tmp_path / "db" / "db.sqlite"
    database.chmod(0o644)
    service.update({"DOWNLOAD_WORKERS": 2})
    assert database.stat().st_mode & 0o777 == 0o644  # an ordinary change leaves it alone
    service.set_api_key(SENTINEL)
    assert database.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("key", STORED_KEYS)
def test_a_stored_null_is_a_config_error_naming_the_key(
    engine: Engine, tmp_path: Path, key: str
) -> None:
    SettingsService(engine, env={}).load(settings_for(tmp_path))
    set_row(tmp_path, key, "null")
    with pytest.raises(ConfigError, match=f"^{key} cannot be empty"):
        SettingsService(engine, env={}).load(settings_for(tmp_path))


def test_a_cleared_api_key_is_stored_as_an_empty_string_and_loads_again(
    engine: Engine, tmp_path: Path
) -> None:
    service = SettingsService(engine, env={})
    service.load(settings_for(tmp_path, NHENTAI_API_KEY=SENTINEL))
    service.set_api_key(None)
    assert stored(tmp_path)["NHENTAI_API_KEY"] == ""
    assert SettingsService(engine, env={}).load(settings_for(tmp_path)).nhentai_api_key is None


def test_a_failed_seed_from_the_config_file_never_shows_the_key(
    engine: Engine, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    with closing(sqlite3.connect(tmp_path / "db" / "db.sqlite")) as connection, connection:
        connection.execute(
            "CREATE TRIGGER refuse BEFORE INSERT ON app_setting "
            "BEGIN SELECT RAISE(ABORT, 'read-only'); END"
        )
    config = tmp_path / "config.toml"
    config.write_text(f'NHENTAI_API_KEY = "{SENTINEL}"\n', encoding="utf-8")
    config.chmod(0o600)
    loaded = load_settings({"DATABASE_PATH": str(tmp_path / "db" / "db.sqlite")}, config)
    # Every other key comes from the environment, so the key's row is the only one seeded and
    # would sit in the error's shown parameters (SQLAlchemy shows only the first ten rows).
    env = {key: "set" for key in STORED_KEYS if key != "NHENTAI_API_KEY"}
    with pytest.raises(SQLAlchemyError) as failed:
        SettingsService(engine, env=env).load(loaded)
    assert SENTINEL not in str(failed.value)
    assert "settings load failed" in caplog.text
    assert SENTINEL not in caplog.text
