"""The run request body, the query values the run routes read and the run answers."""

# Standard library
from typing import Annotated, Any, Literal

# Third party
from fastapi import Query
from pydantic import BaseModel, ConfigDict, StrictInt, StrictStr

# Internal
from app.api.schemas import Answer, GallerySummary
from app.core.validation import MAX_SQLITE_INTEGER
from app.services.runs.spec import RunKind
from app.services.runs.store import ITEM_STATUSES, STATUSES

BeforeId = Annotated[int | None, Query(ge=1, le=MAX_SQLITE_INTEGER)]
AfterPosition = Annotated[int | None, Query(ge=0, le=MAX_SQLITE_INTEGER)]
LogOffset = Annotated[int, Query(ge=0)]


def _one_or_more(words: tuple[str, ...]) -> Any:
    """A query value of one or more of words, comma separated."""
    word = f"(?:{'|'.join(words)})"
    return Query(
        pattern=rf"^{word}(?:,{word})*$",
        description=f"One or more of {', '.join(words)}, comma separated.",
    )


StatusFilter = Annotated[str | None, _one_or_more(STATUSES)]
ItemStatusFilter = Annotated[str | None, _one_or_more(ITEM_STATUSES)]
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


class RunGallery(Answer):
    """One gallery of a run and how it went; gallery is null while its metadata is not in the
    database.
    """

    gallery_id: int
    position: int
    status: str
    error: str | None
    finished_at: str | None
    gallery: GallerySummary | None


class RunGalleryPage(Answer):
    """In run order; next_after is the after_position for the next page, null on the last one."""

    items: list[RunGallery]
    next_after: int | None
