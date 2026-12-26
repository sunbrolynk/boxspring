"""One downloading process per database: the server, or a command line download, never both.

The OS lock on `{database}.lock` goes away with the process, so a crash never leaves it held,
and a held lock proves any run still marked running belongs to a process that is gone.
"""

# Standard library
import logging
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

log = logging.getLogger(__name__)

LOCKED_MESSAGE = "another nhentai-archivist is using this database; queue the job through the API"


class InstanceLockedError(Exception):
    """Another process holds the database's instance lock."""


def _lock(handle: IO[bytes]) -> None:
    if sys.platform == "win32":
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock(handle: IO[bytes]) -> None:
    if sys.platform == "win32":
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(handle, fcntl.LOCK_UN)


@contextmanager
def instance_lock(database_path: Path) -> Iterator[None]:
    """Hold the lock beside database_path for the block; InstanceLockedError at once if taken."""
    path = database_path.with_name(database_path.name + ".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("ab") as handle:
        try:
            _lock(handle)
        except OSError:
            log.error("instance lock refused path=%s", path)
            raise InstanceLockedError(LOCKED_MESSAGE) from None
        log.info("instance lock held path=%s", path)
        try:
            yield
        finally:
            _unlock(handle)
            log.info("instance lock released path=%s", path)
