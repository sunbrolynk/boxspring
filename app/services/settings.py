"""Settings owned by the database: seeded once, then read back through the config parsers.

Every start inserts each missing key from the config file or the defaults and never updates
one that is stored, so config/.env only seeds. A key set in the environment wins over the
stored value on every start, is reported with source "env", and is never copied into the
database. The bootstrap keys are needed before the database opens and are never stored.
"""

# Standard library
import json
import logging
import os
import threading
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal

# Third party
from sqlalchemy import Engine, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError

# Internal
from app.core.config import (
    BOOTSTRAP_KEYS,
    SETTING_KEYS,
    ConfigError,
    SecretStr,
    Settings,
    parse_setting,
)
from app.core.logging import log_failure
from app.db.adopt import protect_database
from app.db.app_models import AppSetting, utc_now
from app.db.session import write

log = logging.getLogger(__name__)

STORED_KEYS = tuple(key for key in SETTING_KEYS if key not in BOOTSTRAP_KEYS)
API_KEY = "NHENTAI_API_KEY"
PATH_KEYS = ("DONTDOWNLOADME_FILEPATH", "DOWNLOADME_FILEPATH", "LIBRARY_PATH")
Source = Literal["env", "stored"]


class SettingLockedError(Exception):
    """The setting is set in the environment, which wins on every start; change it there."""


def _stored_form(value: object) -> object:
    """A parsed value as JSON that parse_setting turns back into the same value."""
    if value is None:
        # Only the API key is ever None; its unset form is an empty string, never null.
        return ""
    if isinstance(value, SecretStr):
        return value.get_secret_value()
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, tuple):
        return list(value)
    return value


def _parsed(key: str, text: str) -> object:
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        raise ConfigError(f"stored setting {key} is not valid JSON") from None
    return parse_setting(key, value)


class SettingsService:
    """The current Settings, replaced whole on every load so a run's snapshot never changes."""

    def __init__(self, engine: Engine, env: Mapping[str, str] | None = None) -> None:
        self._engine = engine
        self._env = os.environ if env is None else env
        self._settings: Settings | None = None
        self._sources: dict[str, Source] = {}
        self._lock = threading.Lock()

    @property
    def current(self) -> Settings:
        if self._settings is None:
            raise RuntimeError("settings read before load()")
        return self._settings

    @property
    def sources(self) -> dict[str, Source]:
        """Where each stored key's value came from; env keys are read-only for the API."""
        return dict(self._sources)

    def load(self, loaded: Settings) -> Settings:
        """Seed the missing keys from loaded, then build Settings from the stored values.

        loaded is load_settings()'s answer: environment, then config file, then defaults.
        Raises ConfigError naming the key when a stored value is unusable.
        """
        env_keys = [key for key in STORED_KEYS if key in self._env]
        log.info("settings load start")
        try:
            stored = self._seed_and_read(loaded, env_keys)
            values: dict[str, Any] = {}
            for key in STORED_KEYS:
                if key in env_keys:
                    values[key.lower()] = getattr(loaded, key.lower())
                else:
                    values[key.lower()] = _parsed(key, stored[key])
        except (ConfigError, SQLAlchemyError) as error:
            log_failure(log, "settings load failed", error)
            raise
        for key in env_keys:
            log.warning(
                "setting %s is set in the environment and overrides the stored value; "
                "change or unset it there",
                key,
            )
        self._sources = {key: "env" if key in env_keys else "stored" for key in STORED_KEYS}
        self._settings = replace(loaded, **values)
        log.info(
            "settings load done stored=%d env=%d", len(STORED_KEYS) - len(env_keys), len(env_keys)
        )
        return self._settings

    def _seed_and_read(self, loaded: Settings, env_keys: list[str]) -> dict[str, str]:
        now = utc_now()
        seeds = [
            {
                "key": key,
                "value": json.dumps(_stored_form(getattr(loaded, key.lower()))),
                "updated_at": now,
            }
            for key in STORED_KEYS
            if key not in env_keys
        ]
        with write(self._engine) as connection:
            if seeds:
                connection.execute(sqlite_insert(AppSetting).on_conflict_do_nothing(), seeds)
            return {
                key: value
                for key, value in connection.execute(select(AppSetting.key, AppSetting.value))
            }

    def public(self) -> dict[str, Any]:
        """Every stored setting as JSON-ready values; the API key only as whether one is set."""
        settings = self.current
        values = {
            key: _stored_form(getattr(settings, key.lower()))
            for key in STORED_KEYS
            if key != API_KEY
        }
        values["nhentai_api_key_set"] = settings.nhentai_api_key is not None
        return values

    def update(self, changes: Mapping[str, object]) -> Settings:
        """Check and store changes, then swap in the new Settings; the API key is not one.

        Raises SettingLockedError for a key set in the environment and ConfigError naming
        the key for anything else wrong; nothing is stored unless every change is good.
        """
        return self._change(changes, allow_api_key=False)

    def set_api_key(self, value: str | None) -> Settings:
        """Store the nhentai API key, or clear it with None; never logged.

        The database file is made owner-only again, since it now holds the key.
        """
        settings = self._change({API_KEY: value or ""}, allow_api_key=True)
        protect_database(settings.database_path)
        return settings

    def _change(self, changes: Mapping[str, object], *, allow_api_key: bool) -> Settings:
        names = ",".join(sorted(changes))
        log.info("settings update start keys=%s", names)
        try:
            with self._lock:
                parsed = {
                    key: self._check(key, value, allow_api_key=allow_api_key)
                    for key, value in changes.items()
                }
                now = utc_now()
                rows = [
                    {"key": key, "value": json.dumps(_stored_form(value)), "updated_at": now}
                    for key, value in parsed.items()
                ]
                if rows:
                    upsert = sqlite_insert(AppSetting)
                    with write(self._engine) as connection:
                        connection.execute(
                            upsert.on_conflict_do_update(
                                index_elements=[AppSetting.key],
                                set_={
                                    "value": upsert.excluded.value,
                                    "updated_at": upsert.excluded.updated_at,
                                },
                            ),
                            rows,
                        )
                self._settings = replace(
                    self.current, **{key.lower(): value for key, value in parsed.items()}
                )
        except (ConfigError, SettingLockedError, SQLAlchemyError) as error:
            log_failure(log, "settings update failed", error, keys=names)
            raise
        log.info("settings changed keys=%s", names)
        return self._settings

    def _check(self, key: str, value: object, *, allow_api_key: bool) -> Any:
        if key not in STORED_KEYS or (key == API_KEY) != allow_api_key:
            raise ConfigError(f"{key} cannot be changed here")
        if key in self._env:
            raise SettingLockedError(f"{key} is set in the environment; change or unset it there")
        if key in PATH_KEYS:
            return self._checked_path(key, value)
        return parse_setting(key, value)

    def _checked_path(self, key: str, value: object) -> Path:
        if not isinstance(value, str) or not Path(value).is_absolute():
            raise ConfigError(f"{key} must be an absolute path")
        path: Path = parse_setting(key, value)
        if path.parent == path:
            raise ConfigError(f"{key} cannot be the root of a drive or file system")
        current = self.current
        for name, folder in (
            ("database", current.database_path.parent),
            ("log", current.log_path),
        ):
            if path.is_relative_to(folder) or folder.is_relative_to(path):
                raise ConfigError(f"{key} cannot be inside or around the {name} folder")
        return path
