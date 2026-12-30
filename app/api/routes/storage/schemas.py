"""The storage answer."""

# Standard library
from typing import Literal

# Internal
from app.api.schemas import Answer

RootName = Literal["library", "database", "logs"]


class Root(Answer):
    """One folder's disk; the sizes are null when it could not be read."""

    name: RootName
    total: int | None
    used: int | None
    free: int | None
    same_as: RootName | None


class LibraryTotals(Answer):
    """What the library index holds: the indexed galleries and the sizes recorded for them."""

    galleries: int
    bytes: int


class Storage(Answer):
    roots: list[Root]
    library: LibraryTotals
