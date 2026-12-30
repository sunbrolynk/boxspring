"""What every command shares: opening the store and the one ladder of failure exits."""

# Standard library
import argparse
import logging
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager

# Third party
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

# Internal
from app.core.config import ConfigError, Settings
from app.core.instance import InstanceLockedError, instance_lock
from app.core.logging import operation
from app.db.adopt import DatabaseError, prepare_database, prepare_unlocked
from app.services.runs.execute import RunOutcome
from app.services.settings import SettingsService

log = logging.getLogger("app.cli")

EXIT_SETUP = RunOutcome.SETUP_FAILED.exit_code
# Everything opening the database and its settings can fail with; each one exits 2.
SETUP_ERRORS = (InstanceLockedError, DatabaseError, ConfigError, SQLAlchemyError, OSError)


@contextmanager
def open_store(
    loaded: Settings, *, lock: bool, change: bool = True
) -> Iterator[tuple[Engine, SettingsService]]:
    """The instance lock when asked, the prepared database and its stored settings; without the
    lock, change=False never creates or upgrades the database.

    Raises one of SETUP_ERRORS; the engine is disposed and the lock released on the way out.
    """
    with ExitStack() as stack:
        if lock:
            stack.enter_context(instance_lock(loaded.database_path))
            engine = prepare_database(loaded.database_path)
        else:
            engine = prepare_unlocked(loaded.database_path, change=change)
        stack.callback(engine.dispose)
        service = SettingsService(engine)
        service.load(loaded)
        yield engine, service


def guarded[T](
    body: Callable[[], T], failed: Callable[[BaseException, RunOutcome], int]
) -> T | int:
    """body's answer, or failed's exit code for the way it failed: setup, Ctrl+C or a bug."""
    try:
        return body()
    except SETUP_ERRORS as error:
        return failed(error, RunOutcome.SETUP_FAILED)
    except KeyboardInterrupt as error:
        return failed(error, RunOutcome.CANCELLED)
    except Exception as error:
        return failed(error, RunOutcome.CRASHED)


def setup_failed(args: argparse.Namespace, error: BaseException) -> int:
    """A command that failed before it could start: its operation's start and end lines are
    logged here, named `{command} {action}`."""
    with operation(f"{args.command} {args.action}", "cli", logger=log) as op:
        op.set(error_type=type(error).__name__)
        op.failed(str(error))
    return EXIT_SETUP
