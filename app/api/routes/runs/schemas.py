"""The run request body, the query values the run routes read and the run answers."""

# Standard library
from typing import Annotated, Any, Literal

# Third party
from fastapi import Query
from pydantic import BaseModel, ConfigDict, StrictInt, StrictStr

# Internal
from app.api.schemas import Answer
from app.core.validation import MAX_SQLITE_INTEGER
from app.services.runs.spec import RunKind
from app.services.runs.store import STATUSES

PageLimit = Annotated[int, Query(ge=1, le=200)]
BeforeId = Annotated[int | None, Query(ge=1, le=MAX_SQLITE_INTEGER)]
LogOffset = Annotated[int, Query(ge=0)]
_STATUS = f"(?:{'|'.join(STATUSES)})"
StatusFilter = Annotated[
    str | None,
    Query(
        pattern=rf"^{_STATUS}(?:,{_STATUS})*$",
        description=f"One or more of {', '.join(STATUSES)}, comma separated.",
    ),
]
KindFilter = Annotated[RunKind | None, Query()]


class RunCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["metadata", "download"]
    ids: list[StrictInt] | None = None
    tags: list[StrictStr] | None = None
    overrides: dict[str, Any] = {}


class Run(Answer):
    """A run with its counts so far; source and options are its stored JSON, null when that
    is unreadable.
    """

    id: int
    kind: str
    trigger: str
    status: str
    source: Any
    options: Any
    ids_total: int
    saved: int
    skipped: int
    not_found: int
    failed: int
    truncated: bool
    queued_at: str
    started_at: str | None
    finished_at: str | None
    error: str | None


class RunPage(Answer):
    """Newest first; next_before is the before= for the next page, null on the last one."""

    runs: list[Run]
    next_before: int | None
