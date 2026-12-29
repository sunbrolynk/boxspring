# Standard library
import logging
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

# Third party
import pytest
from sqlalchemy import Engine, update

# Internal
from app.core.logging import budgeted
from app.db.adopt import prepare_database
from app.db.app_models import AppUser
from app.db.session import write
from app.services.auth import accounts, credentials, second_factor
from tests.conftest import SENTINEL_SEED
from tests.support import OWNER, cheap_owner_hash


def sql(engine: Engine, statement: str, *args: object) -> list[tuple[Any, ...]]:
    database = engine.url.database
    assert database is not None
    with closing(sqlite3.connect(database)) as connection, connection:
        return connection.execute(statement, args).fetchall()


def spend_sign_in_budget(lines: int) -> None:
    """Spend lines of the refused sign-in warning budget, as a flood of guesses would."""
    for _ in range(lines):
        budgeted(logging.getLogger("app.auth"), second_factor.REFUSED_SIGN_IN, "spent")


START = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)


class Now:
    """Stands in for credentials.now: a wall clock that moves only when a test moves it."""

    def __init__(self) -> None:
        self.at = START

    def __call__(self) -> datetime:
        return self.at

    def move(self, **delta: float) -> None:
        self.at += timedelta(**delta)


@pytest.fixture
def now(monkeypatch: pytest.MonkeyPatch) -> Now:
    fake = Now()
    monkeypatch.setattr(credentials, "now", fake)
    return fake


def turn_on(engine: Engine, user_id: int = 1) -> list[str]:
    """Two-factor on with SENTINEL_SEED, as a confirmed setup leaves it; the recovery codes."""
    with write(engine) as connection:
        connection.execute(
            update(AppUser).where(AppUser.id == user_id).values(totp_secret=SENTINEL_SEED)
        )
        return second_factor.replace_recovery_codes(connection, user_id)


@pytest.fixture
def engine(tmp_path: Path, cheap_scrypt: None, now: Now) -> Iterator[Engine]:
    """A database with the account OWNER, its password OWNER_PASSWORD hashed cheaply."""
    built = prepare_database(tmp_path / "db" / "db.sqlite")
    accounts.insert_first_account(built, OWNER, cheap_owner_hash(), via="test")
    try:
        yield built
    finally:
        built.dispose()
