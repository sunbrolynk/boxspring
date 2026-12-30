"""The query values the gallery routes read and the answers they give."""

# Standard library
from typing import Annotated

# Third party
from fastapi import Query
from pydantic import StringConstraints

# Internal
from app.api.schemas import Answer, GallerySummary
from app.services.nhentai.gallery import MAX_TEXT, TAG_TYPES

MAX_TAG_FILTERS = 20
_TAG = rf"^(?:{'|'.join(sorted(TAG_TYPES))}):.+$"
TagFilter = Annotated[
    list[Annotated[str, StringConstraints(pattern=_TAG, max_length=len("character:") + MAX_TEXT)]]
    | None,
    Query(max_length=MAX_TAG_FILTERS, description="type:name, repeated; a gallery has every one."),
]
Language = Annotated[str | None, Query(min_length=1, max_length=MAX_TEXT)]
# A cursor is base64url text this listing handed out; it is checked in full when read.
Cursor = Annotated[str | None, Query(min_length=1, max_length=2048, pattern=r"^[A-Za-z0-9_-]+$")]


class GalleryPage(Answer):
    """next_cursor is the cursor for the next page with the same filters, sort and order, null
    on the last one.
    """

    items: list[GallerySummary]
    next_cursor: str | None


class GalleryRun(Answer):
    """A run that took the gallery, with how the gallery went in it."""

    run_id: int
    status: str
    finished_at: str | None


class GalleryDetail(Answer):
    """A stored gallery in full: tags are names by tag type, runs the newest that took it.

    A value the database holds in a form that cannot be read is null, as is a media_id the
    Rust version stored as 0; upload_date is RFC 3339 in UTC.
    """

    id: int
    title_english: str | None
    title_japanese: str | None
    title_pretty: str | None
    scanlator: str | None
    pages: int | None
    upload_date: str | None
    num_favorites: int | None
    media_id: int | None
    tags: dict[str, list[str]]
    runs: list[GalleryRun]
