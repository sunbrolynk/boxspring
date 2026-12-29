"""Reading log files: the list, numbered lines from the tail or after a cursor, and the raw file.

Line numbers are per physical file, counted from its first byte, so `server.log.1:120` names a
real line on disk. A cursor is `<inode>:<offset>`: a different inode, or a file now shorter than
the offset, means the file was rotated or replaced and the reader starts again from the tail.
"""

# Standard library
import logging
import os
import re
import sys
import threading
from collections.abc import Collection, Iterator
from itertools import islice
from pathlib import Path
from typing import Any, BinaryIO

# Internal
from app.core.logging import LEVELS, LINE_PATTERN, LevelName, local_time, log_failure
from app.services.logs.names import LogNotFoundError, list_files, open_log, parse, run_names

MAX_READ_BYTES = 1024 * 1024
DEFAULT_TAIL_BYTES = 256 * 1024
MAX_SCAN_BYTES = 8 * 1024 * 1024
CHUNK_BYTES = 1024 * 1024
MAX_COUNTED = 256
_POINTER = re.compile(r"(?P<path>.+):(?P<line>[1-9][0-9]{0,18})")

log = logging.getLogger(__name__)

# (path, device, inode, offset) -> newlines before offset, so a poll never recounts the file.
_counted: dict[tuple[str, int, int, int], int] = {}
_counted_lock = threading.Lock()


def list_logs(log_dir: Path, active_runs: Collection[int]) -> dict[str, Any]:
    files = list_files(log_dir)
    return {
        "folder": str(log_dir),
        "total_bytes": sum(file.size for file in files),
        "files": [
            {
                "path": file.name.relpath,
                "kind": file.name.kind,
                "run_id": file.name.run_id,
                "bytes": file.size,
                "modified": local_time(file.modified).isoformat(timespec="seconds"),
                "active": file.name.active(active_runs),
                "deletable": file.name.kept_because(active_runs) is None,
            }
            for file in files
        ],
    }


def _newlines_before(handle: BinaryIO, key: tuple[str, int, int], offset: int) -> int:
    with _counted_lock:
        known = _counted.get((*key, offset))
    if known is not None:
        return known
    handle.seek(0)
    count, remaining = 0, offset
    while remaining > 0 and (chunk := handle.read(min(CHUNK_BYTES, remaining))):
        count += chunk.count(b"\n")
        remaining -= len(chunk)
    return count


def _remember(key: tuple[str, int, int], offset: int, newlines: int) -> None:
    with _counted_lock:
        if len(_counted) >= MAX_COUNTED:
            _counted.clear()
        _counted[(*key, offset)] = newlines


def _window(handle: BinaryIO, start: int, end: int) -> tuple[int, bytes]:
    """Where the whole lines in [start, end) begin, and those lines.

    A line that starts before start is left out; one that is not finished by end is left for
    the next read.
    """
    begin = max(start - 1, 0)
    handle.seek(begin)
    data = handle.read(end - begin)
    if start > 0:
        cut = data.find(b"\n")
        if cut == -1:
            return end, b""
        begin, data = begin + cut + 1, data[cut + 1 :]
    return begin, data[: data.rfind(b"\n") + 1]


def _parsed(data: bytes, first: int) -> list[list[dict[str, Any]]]:
    """data's lines numbered from first, grouped as records: a line that does not start with
    `[` continues the one before and carries its time, level, logger and context."""
    records: list[list[dict[str, Any]]] = []
    fields: dict[str, Any] = {"time": None, "level": None, "logger": None, "context": {}}
    for n, raw in enumerate(data.split(b"\n")[:-1], first):
        text = raw.decode("utf-8", "replace").removesuffix("\r")
        if text.startswith("[") or not records:
            found = LINE_PATTERN.match(text)
            if found is None:
                fields = {"time": None, "level": None, "logger": None, "context": {}}
            else:
                time, level, logger, context = found.groups()
                pairs = (pair.split("=", 1) for pair in context.split())
                fields = {"time": time, "level": level, "logger": logger, "context": dict(pairs)}
                text = text[found.end() :]
            records.append([])
        records[-1].append({"n": n, **fields, "text": text, "raw": raw})
    return records


def _filtered(
    records: list[list[dict[str, Any]]], level: LevelName | None, q: str | None
) -> list[dict[str, Any]]:
    """The lines of every record at level or above whose lines hold q, ignoring case."""
    least = LEVELS.index(level) if level else 0
    wanted = q.casefold() if q else None
    lines = []
    for record in records:
        found = record[0]["level"]
        if level and (found is None or LEVELS.index(found) < least):
            continue
        if wanted and not any(
            wanted in line["raw"].decode("utf-8", "replace").casefold() for line in record
        ):
            continue
        lines += record
    return lines


def read_lines(
    log_dir: Path,
    path: str,
    *,
    tail_bytes: int = DEFAULT_TAIL_BYTES,
    level: LevelName | None = None,
    q: str | None = None,
    after: str | None = None,
    keep_raw: bool = False,
) -> dict[str, Any]:
    """Numbered whole lines of the log file path: the last tail_bytes, or up to
    MAX_READ_BYTES written after the cursor `after`, `<inode>:<offset>` in digits.

    With level or q only matching records come back, from at most the last MAX_SCAN_BYTES, and
    at most tail_bytes of them. truncated says part of the file was left out. keep_raw keeps
    each line's bytes as they are on disk under "raw".
    """
    name = parse(path)
    with open_log(log_dir, name) as handle:
        info = os.fstat(handle.fileno())
        key = (name.relpath, info.st_dev, info.st_ino)
        size = info.st_size
        inode, offset = map(int, after.split(":")) if after else (info.st_ino, 0)
        reset = inode != info.st_ino or offset > size
        filtering = bool(level or q)
        if after is not None and not reset:
            start, end = offset, min(size, offset + MAX_READ_BYTES)
        else:
            start, end = max(0, size - (MAX_SCAN_BYTES if filtering else tail_bytes)), size
        begin, data = _window(handle, start, end)
        newlines = _newlines_before(handle, key, begin)
    _remember(key, begin + len(data), newlines + data.count(b"\n"))
    lines = _filtered(_parsed(data, newlines + 1), level, q)
    cut = False
    if filtering:
        kept, total = len(lines), 0
        while kept and total + len(lines[kept - 1]["raw"]) + 1 <= tail_bytes:
            kept -= 1
            total += len(lines[kept]["raw"]) + 1
        cut, lines = kept > 0, lines[kept:]
    return {
        "path": name.relpath,
        "cursor": f"{info.st_ino}:{begin + len(data)}",
        "start_line": newlines + 1,
        "lines": [{k: v for k, v in line.items() if keep_raw or k != "raw"} for line in lines],
        "truncated": cut or (begin > 0 if after is None or reset else end < size),
        "scanned_bytes": end - start,
        "reset": reset,
    }


class NoSuchLineError(Exception):
    """The log file has no finished line by that number."""


def pointer(path: str, line: int) -> str:
    """`<relpath>:<line>`, the one form a line of a log file is pointed at in."""
    return f"{path}:{line}"


def split_pointer(text: str) -> tuple[str, int | None]:
    """The path and line number of a pointer; text and None when it names no line."""
    found = _POINTER.fullmatch(text)
    return (found["path"], int(found["line"])) if found else (text, None)


def read_around(
    log_dir: Path,
    path: str,
    line: int,
    context: int,
    *,
    level: LevelName | None = None,
    q: str | None = None,
) -> list[dict[str, Any]]:
    """Lines line-context to line+context of the log file path, numbered and filtered as
    read_lines numbers and filters them, each with its bytes under "raw".

    NoSuchLineError when the file has no finished line numbered line.
    """
    name = parse(path)
    first = max(1, line - context)
    with open_log(log_dir, name) as handle:
        data = b"".join(islice(handle, first - 1, min(line + context, sys.maxsize)))
    records = _parsed(data, first)
    if not any(found["n"] == line for record in records for found in record):
        raise NoSuchLineError(f"{name.relpath} has no line {line}")
    return _filtered(records, level, q)


def last_problem(log_dir: Path, run_id: int) -> str | None:
    """A pointer to the last WARNING or worse line in a run's log, None when it has none.

    Counted once the run's handler is closed, so nothing writes the file meanwhile. A log that
    cannot be read is logged and gives None, so a finished run never fails over its pointer.
    """
    least = LEVELS.index("WARNING")
    for name in reversed(run_names(run_id)):
        last = None
        try:
            with open_log(log_dir, name) as handle:
                for n, raw in enumerate(handle, 1):
                    found = raw.startswith(b"[") and LINE_PATTERN.match(
                        raw.decode("utf-8", "replace")
                    )
                    if found and LEVELS.index(found[2]) >= least:
                        last = n
        except LogNotFoundError:
            continue
        except OSError as error:
            log_failure(log, "run log not read", error, level=logging.WARNING, path=name.relpath)
            return None
        if last is not None:
            return pointer(name.relpath, last)
    return None


def download(log_dir: Path, path: str) -> tuple[str, Iterator[bytes]]:
    """A file name for path, and its bytes as they were when opened, in pieces.

    The file is opened here, so a missing one fails before any answer starts, and closed when
    the pieces run out or are dropped, so no handle is left to block a rotation.
    """
    name = parse(path)
    handle = open_log(log_dir, name)
    size = os.fstat(handle.fileno()).st_size

    def pieces() -> Iterator[bytes]:
        with handle:
            remaining = size
            while remaining > 0 and (piece := handle.read(min(CHUNK_BYTES, remaining))):
                remaining -= len(piece)
                yield piece

    return name.relpath.replace("/", "-"), pieces()


def read_run_log(log_dir: Path, run_id: int, offset: int) -> tuple[bytes, int] | None:
    """Up to MAX_READ_BYTES from offset across a run's rotated file then its current one, and
    the next offset.

    None when neither file exists. Each file is opened, read and closed here, so no handle
    stays open to block a rotation.
    """
    found = False
    chunks: list[bytes] = []
    skip = offset
    wanted = MAX_READ_BYTES
    for name in run_names(run_id):
        try:
            handle = open_log(log_dir, name)
        except LogNotFoundError:
            continue
        found = True
        with handle:
            size = handle.seek(0, 2)
            if skip >= size:
                skip -= size
                continue
            handle.seek(skip)
            chunk = handle.read(wanted)
        skip = 0
        chunks.append(chunk)
        wanted -= len(chunk)
        if wanted <= 0:
            break
    if not found:
        return None
    data = b"".join(chunks)
    return data, offset + len(data)
