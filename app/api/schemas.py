"""Request types more than one route package uses."""

# Standard library
from typing import Annotated

# Third party
from fastapi import Path

# Internal
from app.core.validation import MAX_SQLITE_INTEGER

RowId = Annotated[int, Path(ge=1, le=MAX_SQLITE_INTEGER)]
