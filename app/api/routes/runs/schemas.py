"""The run request body and the query values the run routes read."""

# Standard library
from typing import Annotated, Any, Literal

# Third party
from fastapi import Query
from pydantic import BaseModel, ConfigDict, StrictInt, StrictStr

# Internal
from app.core.validation import MAX_SQLITE_INTEGER

PageLimit = Annotated[int, Query(ge=1, le=200)]
BeforeId = Annotated[int | None, Query(ge=1, le=MAX_SQLITE_INTEGER)]
LogOffset = Annotated[int, Query(ge=0)]


class RunCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["metadata", "download"]
    ids: list[StrictInt] | None = None
    tags: list[StrictStr] | None = None
    overrides: dict[str, Any] = {}
