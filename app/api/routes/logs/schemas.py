"""The query values the log routes read and the answers they give."""

# Standard library
from typing import Annotated

# Third party
from fastapi import Query

# Internal
from app.api.schemas import Answer
from app.core.logging import LevelName
from app.services.logs.names import Kind
from app.services.logs.reader import MAX_READ_BYTES

# Longer than any allowlisted name (`runs/` and a 19-digit id), so nothing longer is read.
LogPath = Annotated[str, Query(min_length=1, max_length=40)]
TailBytes = Annotated[int, Query(ge=1, le=MAX_READ_BYTES)]
Level = Annotated[LevelName | None, Query()]
Search = Annotated[str | None, Query(min_length=1, max_length=200)]
Cursor = Annotated[str | None, Query(pattern=r"^[0-9]{1,20}:[0-9]{1,20}$")]


class LogFile(Answer):
    """A file in the log folder; run_id is set for a run's log only."""

    path: str
    kind: Kind
    run_id: int | None
    bytes: int
    modified: str
    active: bool
    deletable: bool


class LogList(Answer):
    folder: str
    total_bytes: int
    files: list[LogFile]


class LogLine(Answer):
    """One numbered line with the time, level, logger and context of the record it belongs to;
    they are null when that record does not start in the log's own format.
    """

    n: int
    time: str | None
    level: LevelName | None
    logger: str | None
    context: dict[str, str]
    text: str


class LogLines(Answer):
    """Whole lines from start_line; cursor reads on from the end of these as after=."""

    path: str
    cursor: str
    start_line: int
    lines: list[LogLine]
    truncated: bool
    scanned_bytes: int
    reset: bool
