"""Request types more than one route package uses."""

# Standard library
from typing import Annotated

# Third party
from fastapi import Path

# Internal
from app.core.validation import MAX_SQLITE_INTEGER

RowId = Annotated[int, Path(ge=1, le=MAX_SQLITE_INTEGER)]
# The longest two-factor or recovery code body read; a recovery code is 26 plus its separators.
CODE_MAX = 64
# A password body cap, kept above passwords.MAX_LENGTH so a long password meets the rule's
# own named refusal instead of a bare 422.
PASSWORD_BODY_MAX = 1024
