"""API tokens for scripts: list, create (the secret is shown once) and revoke.

Only a signed-in browser session can manage tokens; a token never can.
"""

# Standard library
from typing import Annotated, Any

# Third party
from fastapi import APIRouter, Request, Response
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
from app.api.deps import AdminSessionCaller, RowId, RuntimeDep, client
from app.services.auth import accounts, credentials
from app.services.auth.scopes import SCOPE_WORDS, Scope
from app.services.runtime import NotFoundError

router = APIRouter(prefix="/tokens")


class TokenBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: StrictStr = Field(max_length=256)
    scope: Annotated[
        Scope,
        PlainValidator(Scope.from_word),
        WithJsonSchema({"type": "string", "enum": list(SCOPE_WORDS)}),
    ]
    expires_days: StrictInt = Field(
        default=credentials.TOKEN_DAYS_DEFAULT, ge=1, le=credentials.TOKEN_DAYS_MAX
    )
    current_password: StrictStr | None = Field(default=None, max_length=1024)


@router.get("")
def list_tokens(runtime: RuntimeDep, caller: AdminSessionCaller) -> dict[str, Any]:
    return {"tokens": credentials.list_tokens(runtime.engine, caller.user_id)}


@router.post("", status_code=201)
def create_token(
    runtime: RuntimeDep, request: Request, caller: AdminSessionCaller, body: TokenBody
) -> dict[str, Any]:
    secret, row = accounts.create_api_token(
        runtime.engine,
        runtime.throttle,
        caller,
        credentials.TokenRequest(body.name, body.scope, body.expires_days),
        body.current_password,
        client(request),
    )
    return {**row, "token": secret}


@router.delete("/{token_id}", status_code=204)
def revoke_token(
    runtime: RuntimeDep,
    caller: AdminSessionCaller,
    token_id: RowId,
) -> Response:
    if not credentials.revoke_token(runtime.engine, token_id, caller.user_id, via="api"):
        raise NotFoundError(f"token {token_id} not found")
    return Response(status_code=204)
