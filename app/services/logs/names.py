"""The one allowlist of log file names, and the only way a log file's path is built or opened.

A name is matched whole and the path rebuilt from its parsed parts, never joined from the text
given. Paths are checked lexically with lstat, never resolved, so no link is followed; anything
else in the folder (the Rust version's dated logs, a user's own files) is never touched.
"""

# Standard library
import errno
import logging
import os
import re
import stat
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Literal

# Internal
from app.core.files import plain_stat
from app.core.logging import SECURITY_LOG, SERVER_LOG, budgeted, log_failure

log = logging.getLogger(__name__)

RUNS_FOLDER = "runs"
_NAME = re.compile(
    r"(?P<server>server\.log(?:\.(?P<backup>[1-9][0-9]?))?)"
    r"|(?P<security>security\.log(?:\.(?P<day>[0-9]{4}-[0-9]{2}-[0-9]{2}))?)"
    r"|runs/(?P<run>[1-9][0-9]{0,18})\.log(?P<rotated>\.1)?"
)
_OPEN_FLAGS = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)

Kind = Literal["server", "security", "run"]


class LogNotFoundError(Exception):
    """No allowlisted log file by that name, or one that is not a plain file."""

    def __init__(self) -> None:
        super().__init__("no such log file")


@dataclass(frozen=True)
class LogName:
    """An allowlisted log file: its kind, the run it belongs to and its rotation suffix."""

    kind: Kind
    run_id: int | None = None
    # ".1" to ".99" for server.log, ".YYYY-MM-DD" for security.log, ".1" for a run log.
    suffix: str = ""

    @property
    def relpath(self) -> str:
        if self.kind == "run":
            return f"{RUNS_FOLDER}/{self.run_id}.log{self.suffix}"
        base = SERVER_LOG if self.kind == "server" else SECURITY_LOG
        return base + self.suffix

    @property
    def current(self) -> bool:
        """The file a handler writes to, not a rotated one."""
        return not self.suffix

    def path(self, log_dir: Path) -> Path:
        return log_dir / self.relpath

    def active(self, active_runs: Collection[int]) -> bool:
        """A handler may be writing it: the current server.log or security.log, or either file
        of a run that has not ended."""
        if self.kind == "run":
            return self.run_id in active_runs
        return self.current

    def kept_because(self, active_runs: Collection[int]) -> str | None:
        """Why it cannot be deleted, None when it can."""
        if self.kind == "security":
            return "security.log files are removed only after SECURITY_LOG_DAYS"
        if self.kind == "server" and self.current:
            return "server.log is being written; only its rotated files can be deleted"
        if self.active(active_runs):
            return f"run {self.run_id} has not ended; its log can be deleted once it has"
        return None


def parse(text: str) -> LogName:
    """The allowlisted name text is, whole; LogNotFoundError for anything else."""
    found = _NAME.fullmatch(text)
    if found is None:
        raise LogNotFoundError
    if found["server"]:
        return LogName("server", suffix=f".{found['backup']}" if found["backup"] else "")
    if found["security"]:
        return LogName("security", suffix=f".{found['day']}" if found["day"] else "")
    return LogName("run", int(found["run"]), found["rotated"] or "")


def run_names(run_id: int) -> list[LogName]:
    """A run's rotated file first, then its current one, as a reader walks them."""
    return [LogName("run", run_id, ".1"), LogName("run", run_id)]


def _refused(path: Path) -> None:
    budgeted(
        log,
        "refused log file",
        "log file left alone: a link or not a plain file or folder path=%s",
        path,
    )


def checked(log_dir: Path, name: LogName) -> tuple[Path, os.stat_result | None]:
    """name's path and its lstat, None when absent; LogNotFoundError, with a warning, when the
    runs folder or the file is anything but a plain folder and a plain file."""
    path = name.path(log_dir)
    try:
        if name.kind == "run" and plain_stat(path.parent, stat.S_ISDIR) is None:
            return path, None
        return path, plain_stat(path)
    except FileExistsError as error:
        _refused(Path(error.filename))
        raise LogNotFoundError from None


def open_log(log_dir: Path, name: LogName) -> BinaryIO:
    """name opened for reading; LogNotFoundError when it is absent, not a plain file, or was
    swapped for another file between the check and the open. Any other failure to open is
    logged and raised as it is."""
    path, before = checked(log_dir, name)
    if before is None:
        raise LogNotFoundError
    try:
        descriptor = os.open(path, _OPEN_FLAGS)
    except FileNotFoundError:
        raise LogNotFoundError from None
    except OSError as error:
        if error.errno == errno.ELOOP:
            _refused(path)
            raise LogNotFoundError from None
        log_failure(log, "log file not opened", error, path=name.relpath)
        raise
    handle = os.fdopen(descriptor, "rb")
    try:
        opened = os.fstat(handle.fileno())
        if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(before, opened):
            _refused(path)
            raise LogNotFoundError
    except BaseException:
        handle.close()
        raise
    return handle


@dataclass(frozen=True)
class LogFile:
    name: LogName
    size: int
    modified: float


def _files_in(folder: Path, prefix: str) -> list[LogFile]:
    found = []
    with os.scandir(folder) as entries:
        for entry in entries:
            try:
                name = parse(prefix + entry.name)
            except LogNotFoundError:
                continue
            try:
                info = plain_stat(Path(entry.path))
            except FileExistsError:
                _refused(Path(entry.path))
                continue
            if info is not None:
                found.append(LogFile(name, info.st_size, info.st_mtime))
    return found


def list_files(log_dir: Path) -> list[LogFile]:
    """Every allowlisted plain file in log_dir and its runs folder, newest first.

    An allowlisted name that is a link or not a plain file is left out, and so is a runs folder
    that is a link or not a folder, with everything in it; a warning says so.
    """
    files: list[LogFile] = []
    if log_dir.is_dir():
        files += _files_in(log_dir, "")
        try:
            runs = plain_stat(log_dir / RUNS_FOLDER, stat.S_ISDIR)
        except FileExistsError:
            _refused(log_dir / RUNS_FOLDER)
            runs = None
        if runs is not None:
            files += _files_in(log_dir / RUNS_FOLDER, f"{RUNS_FOLDER}/")
    return sorted(files, key=lambda file: (file.modified, file.name.relpath), reverse=True)
