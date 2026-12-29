"""Removing log files: a deleted run's logs, a delete asked for over the API, and retention.

Only allowlisted names are ever removed, through the same checks every read goes through, so a
link is never followed and a file the app did not write is never touched.
"""

# Standard library
import logging
import time
from collections import defaultdict
from collections.abc import Collection
from contextlib import nullcontext
from datetime import date, timedelta
from pathlib import Path

# Internal
from app.core.logging import (
    SECURITY_LOGGER,
    fields_text,
    local_time,
    log_failure,
    operation,
    server_log_lock,
)
from app.services.logs.names import (
    LogFile,
    LogName,
    LogNotFoundError,
    checked,
    list_files,
    parse,
    run_names,
)

log = logging.getLogger(__name__)
security_log = logging.getLogger(SECURITY_LOGGER + ".logs")
WINDOWS_SHARING_VIOLATION = 32


class LogInUseError(Exception):
    """The log file is being written, or is kept by a rule; the message says which."""


class LogAccessError(Exception):
    """The system refused the app permission to remove a log file."""


def _remove(log_dir: Path, name: LogName) -> int | None:
    """Unlink name and return the bytes it held, None when it is not there; LogNotFoundError
    when something other than a plain file is in its place."""
    path, found = checked(log_dir, name)
    if found is None:
        return None
    with server_log_lock() if name.kind == "server" else nullcontext():
        path.unlink()
    return found.st_size


def remove_run_log(log_dir: Path, run_id: int) -> None:
    """Remove both files of a run whose history row is gone; LogNotFoundError when something
    other than a plain file is in the place of either."""
    for name in run_names(run_id):
        _remove(log_dir, name)


def _security_line(message: str, **fields: object) -> None:
    names, values = fields_text(fields)
    security_log.info(message + names, *values)


def delete_log(log_dir: Path, path: str, active_runs: Collection[int]) -> None:
    """Delete the log file path; LogInUseError when a handler may be writing it or a rule
    keeps it, LogNotFoundError when there is no such plain file, LogAccessError when the system
    refuses the app permission.

    Every deletion and every refusal is a security.log line; a refused permission is logged as
    a failure instead.
    """
    try:
        name = parse(path)
        reason = name.kept_because(active_runs)
        if reason is not None:
            raise LogInUseError(reason)
        try:
            freed = _remove(log_dir, name)
        except PermissionError as error:
            if getattr(error, "winerror", None) == WINDOWS_SHARING_VIOLATION:
                raise LogInUseError(
                    "the file is open in another program; try again later"
                ) from None
            log_failure(log, "log file not deleted", error, path=name.relpath)
            raise LogAccessError(
                "permission to delete the file was refused; check who owns the log folder "
                "and its permissions"
            ) from None
        if freed is None:
            raise LogNotFoundError
    except (LogInUseError, LogNotFoundError) as error:
        _security_line("log file delete refused", path=path, reason=error)
        raise
    _security_line("log file deleted", path=name.relpath, bytes=freed)


def _expired(
    files: list[LogFile], server_files: int, security_days: int, today: date
) -> list[LogFile]:
    """server.log backups past the kept count, and security.log days older than kept."""
    oldest_kept = today - timedelta(days=security_days)
    doomed = []
    for file in files:
        name = file.name
        if name.kind == "server" and not name.current:
            if int(name.suffix[1:]) > server_files:
                doomed.append(file)
        elif name.kind == "security" and not name.current and security_days:
            try:
                day = date.fromisoformat(name.suffix[1:])
            except ValueError:
                continue
            if day < oldest_kept:
                doomed.append(file)
    return doomed


def _over_budget(
    files: list[LogFile], doomed: list[LogFile], max_bytes: int, active_runs: Collection[int]
) -> list[LogFile]:
    """The logs of the oldest ended runs, whole runs at a time, until what is left fits."""
    total = sum(file.size for file in files) - sum(file.size for file in doomed)
    runs: dict[int, list[LogFile]] = defaultdict(list)
    for file in files:
        run_id = file.name.run_id
        if run_id is not None and run_id not in active_runs:
            runs[run_id].append(file)
    evicted = []
    for run_id in sorted(runs):
        if total <= max_bytes:
            break
        evicted += runs[run_id]
        total -= sum(file.size for file in runs[run_id])
    return evicted


def apply_retention(
    log_dir: Path,
    *,
    server_files: int,
    security_days: int,
    max_bytes: int,
    active_runs: Collection[int],
) -> None:
    """Delete server.log backups past server_files, security.log days older than security_days
    (0 keeps every day) and then, when max_bytes is not 0 and the allowlisted files hold more,
    the logs of the oldest ended runs until they fit.

    server.log, the current security.log and the logs of runs not yet ended are never deleted.
    A file that cannot be removed is logged and the rest are still removed; that, or a folder
    that cannot be read, ends the operation failed.
    """
    with operation("log retention", "server", logger=log) as op:
        try:
            files = list_files(log_dir)
        except OSError as error:
            log_failure(log, "log folder not read", error, level=logging.WARNING)
            op.failed("log folder not read")
            return
        today = local_time(time.time()).date()
        doomed = _expired(files, server_files, security_days, today)
        if max_bytes:
            doomed += _over_budget(files, doomed, max_bytes, active_runs)
        deleted = freed = failed = 0
        for file in doomed:
            try:
                removed = _remove(log_dir, file.name)
            except (OSError, LogNotFoundError) as error:
                failed += 1
                log_failure(
                    log,
                    "log file not removed",
                    error,
                    level=logging.WARNING,
                    path=file.name.relpath,
                )
                continue
            if removed is not None:
                deleted += 1
                freed += removed
        total = sum(file.size for file in files) - freed
        op.set(deleted=deleted, bytes_freed=freed, total_bytes=total)
        if failed:
            op.failed(f"{failed} log files not removed")
        if max_bytes and total > max_bytes:
            log.warning(
                "log folder still over LOG_MAX_MB after retention total_bytes=%d max_bytes=%d",
                total,
                max_bytes,
            )
