"""The login body, code being the two-factor or recovery code sent with the password, and the
answers about the caller and the account's sessions.
"""

# Standard library
from typing import Annotated

# Third party
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr

# Internal
from app.api.schemas import CODE_MAX, PASSWORD_BODY_MAX, SCOPE_SCHEMA, Answer
from app.services.auth.credentials import Kind


class LoginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: StrictStr = Field(max_length=256)
    password: StrictStr = Field(max_length=PASSWORD_BODY_MAX)
    remember: StrictBool = False
    code: StrictStr | None = Field(default=None, max_length=CODE_MAX)


class CallerInfo(Answer):
    """Who is signed in, and how."""

    user_id: int
    username: str
    kind: Kind
    scope: Annotated[str, SCOPE_SCHEMA]


class SessionInfo(Answer):
    """A browser session; current marks the one asking."""

    id: int
    created_at: str
    last_used_at: str | None
    expires_at: str | None
    remember: bool
    ip: str | None
    user_agent: str | None
    current: bool


class SessionList(Answer):
    sessions: list[SessionInfo]
