"""API tokens for scripts: list, create (the secret is shown once) and revoke.

Only a signed-in browser session can manage tokens; a token never can.
"""

# Standard library
from typing import Any

# Third party
from fastapi import APIRouter, Request, Response

# Internal
from app.api.deps import AdminSessionCaller, RuntimeDep, client
from app.api.routes.tokens.schemas import NewToken, TokenBody, TokenList
from app.api.schemas import RowId
from app.services.auth import accounts, credentials
from app.services.runtime import NotFoundError

router = APIRouter(prefix="/tokens")


@router.get("", response_model=TokenList)
def list_tokens(runtime: RuntimeDep, caller: AdminSessionCaller) -> dict[str, Any]:
    return {"tokens": credentials.list_tokens(runtime.engine, caller.user_id)}


@router.post("", status_code=201, response_model=NewToken)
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
        body.code,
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
