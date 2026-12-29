"""Sign in and out, see who is signed in, and list or end the account's browser sessions."""

# Standard library
from typing import Any

# Third party
from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr

# Internal
from app.api.deps import (
    ReadCaller,
    RowId,
    RuntimeDep,
    SessionCaller,
    clear_session_cookie,
    client,
    set_session_cookie,
)
from app.services.auth import accounts, credentials
from app.services.runtime import NotFoundError

router = APIRouter()


class LoginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: StrictStr = Field(max_length=256)
    password: StrictStr = Field(max_length=1024)
    remember: StrictBool = False


@router.post("/session", status_code=204)
def log_in(runtime: RuntimeDep, request: Request, body: LoginBody) -> Response:
    secret = accounts.login(
        runtime.engine,
        runtime.throttle,
        body.username,
        body.password,
        remember=body.remember,
        client=client(request),
    )
    response = Response(status_code=204)
    set_session_cookie(response, request, secret, body.remember)
    return response


@router.get("/session")
def who_am_i(caller: ReadCaller) -> dict[str, Any]:
    return {
        "user_id": caller.user_id,
        "username": caller.username,
        "kind": caller.kind,
        "scope": caller.scope.word,
    }


@router.delete("/session", status_code=204)
def log_out(runtime: RuntimeDep, request: Request, caller: SessionCaller) -> Response:
    credentials.end_session(runtime.engine, caller.user_id, caller.credential_id, reason="logout")
    response = Response(status_code=204)
    clear_session_cookie(response, request)
    return response


@router.get("/sessions")
def list_sessions(runtime: RuntimeDep, caller: SessionCaller) -> dict[str, Any]:
    return {
        "sessions": credentials.list_sessions(runtime.engine, caller.user_id, caller.credential_id)
    }


@router.delete("/sessions/{session_id}", status_code=204)
def end_session(
    runtime: RuntimeDep,
    caller: SessionCaller,
    session_id: RowId,
) -> Response:
    if not credentials.end_session(runtime.engine, caller.user_id, session_id, reason="revoked"):
        raise NotFoundError(f"session {session_id} not found")
    return Response(status_code=204)


@router.delete("/sessions", status_code=204)
def end_every_session(runtime: RuntimeDep, request: Request, caller: SessionCaller) -> Response:
    credentials.end_every_session(runtime.engine, caller.user_id)
    response = Response(status_code=204)
    clear_session_cookie(response, request)
    return response
