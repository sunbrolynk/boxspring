"""The query values the log routes read."""

# Standard library
from typing import Annotated, Literal

# Third party
from fastapi import Query

# Internal
from app.services.logs.reader import MAX_READ_BYTES

# Longer than any allowlisted name (`runs/` and a 19-digit id), so nothing longer is read.
LogPath = Annotated[str, Query(min_length=1, max_length=40)]
TailBytes = Annotated[int, Query(ge=1, le=MAX_READ_BYTES)]
Level = Annotated[Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] | None, Query()]
Search = Annotated[str | None, Query(min_length=1, max_length=200)]
Cursor = Annotated[str | None, Query(pattern=r"^[0-9]{1,20}:[0-9]{1,20}$")]
