"""The query values the tag route reads and the answer it gives."""

# Standard library
from typing import Annotated

# Third party
from fastapi import Query

# Internal
from app.api.schemas import Answer
from app.services.nhentai.gallery import TagType

TypeFilter = Annotated[TagType | None, Query(alias="type")]


class TagCount(Answer):
    type: str
    name: str
    galleries: int


class TagList(Answer):
    """Most used first; a tag no stored gallery carries is not listed."""

    items: list[TagCount]
