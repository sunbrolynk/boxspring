"""The token creation body, the scope read as one of its words, and the token answers."""

# Standard library
from typing import Annotated

# Third party
from pydantic import BaseModel, ConfigDict, Field, PlainValidator, StrictInt, StrictStr

# Internal
from app.api.schemas import CODE_MAX, PASSWORD_BODY_MAX, SCOPE_SCHEMA, Answer
from app.services.auth import credentials
from app.services.auth.scopes import Scope

ScopeWord = Annotated[
    Scope,
    PlainValidator(Scope.from_word),
    SCOPE_SCHEMA,
]


class TokenBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: StrictStr = Field(max_length=credentials.NAME_MAX)
    scope: ScopeWord
    expires_days: StrictInt = Field(
        default=credentials.TOKEN_DAYS_DEFAULT, ge=1, le=credentials.TOKEN_DAYS_MAX
    )
    current_password: StrictStr | None = Field(default=None, max_length=PASSWORD_BODY_MAX)
    code: StrictStr | None = Field(default=None, max_length=CODE_MAX)


class TokenInfo(Answer):
    """A token as listed; scope is the stored word, never the secret."""

    id: int
    user_id: int
    name: str | None
    scope: str
    display_prefix: str | None
    created_at: str
    last_used_at: str | None
    expires_at: str | None
    revoked_at: str | None


class TokenList(Answer):
    tokens: list[TokenInfo]


class NewToken(TokenInfo):
    """A token just made, with its secret, shown this once."""

    token: str
