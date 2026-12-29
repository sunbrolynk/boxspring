"""The token creation body; the scope is read as one of its words."""

# Standard library
from typing import Annotated

# Third party
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PlainValidator,
    StrictInt,
    StrictStr,
    WithJsonSchema,
)

# Internal
from app.api.schemas import CODE_MAX, PASSWORD_BODY_MAX
from app.services.auth import credentials
from app.services.auth.scopes import SCOPE_WORDS, Scope

ScopeWord = Annotated[
    Scope,
    PlainValidator(Scope.from_word),
    WithJsonSchema({"type": "string", "enum": list(SCOPE_WORDS)}),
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
