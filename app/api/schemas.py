"""Types more than one route package uses: request values, the answer base and the error body."""

# Standard library
from typing import Annotated, NotRequired, TypedDict

# Third party
from fastapi import Path, Query
from pydantic import BaseModel, ConfigDict, WithJsonSchema

# Internal
from app.core.validation import MAX_SQLITE_INTEGER
from app.services.auth.scopes import SCOPE_WORDS

RowId = Annotated[int, Path(ge=1, le=MAX_SQLITE_INTEGER)]
PageLimit = Annotated[int, Query(ge=1, le=200)]
Search = Annotated[str | None, Query(min_length=1, max_length=200)]
# The longest two-factor or recovery code body read; a recovery code is 26 plus its separators.
CODE_MAX = 64
# A password body cap, kept above passwords.MAX_LENGTH so a long password meets the rule's
# own named refusal instead of a bare 422.
PASSWORD_BODY_MAX = 1024
SCOPE_SCHEMA = WithJsonSchema({"type": "string", "enum": list(SCOPE_WORDS)})


class Answer(BaseModel):
    """An answer's shape, checked against what the service returned and never reshaping it:
    strict, so no value is coerced, and an unlisted key fails instead of being dropped.
    """

    model_config = ConfigDict(strict=True, extra="forbid")


class GallerySummary(Answer):
    """A stored gallery, small enough for a grid: its titles, size, date and key tags.

    A value the database holds in a form that cannot be read is null; upload_date is RFC 3339
    in UTC.
    """

    id: int
    title_english: str | None
    title_japanese: str | None
    title_pretty: str | None
    pages: int | None
    upload_date: str | None
    artists: list[str]
    groups: list[str]
    parodies: list[str]
    languages: list[str]


class ErrorBody(TypedDict):
    """Every refusal but a request that breaks its schema; code is a word a client may test."""

    detail: str
    code: NotRequired[str]
