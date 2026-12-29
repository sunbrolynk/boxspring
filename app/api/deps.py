"""What a route may ask FastAPI for: the runtime, the caller and the scope a route needs."""

# Standard library
from typing import Annotated

# Third party
from fastapi import Depends, Request, Response
from fastapi.security import APIKeyCookie, HTTPAuthorizationCredentials, HTTPBearer

# Internal
from app.core.logging import current_actor
from app.services.auth import credentials
from app.services.auth.accounts import Client
from app.services.auth.credentials import SESSION_COOKIE, Caller
from app.services.auth.errors import AuthError, ForbiddenError
from app.services.auth.scopes import Scope
from app.services.runtime import Runtime

UNAUTHENTICATED = "sign in, or send a valid API token as a Bearer token"
# Declared so the OpenAPI schema documents both ways in; the raw header and cookie decide.
_bearer = HTTPBearer(auto_error=False)
_cookie = APIKeyCookie(name=SESSION_COOKIE, auto_error=False)


def _runtime(request: Request) -> Runtime:
    runtime: Runtime = request.app.state.runtime
    return runtime


RuntimeDep = Annotated[Runtime, Depends(_runtime)]


def _caller(
    request: Request,
    runtime: RuntimeDep,
    _bearer_token: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    session: Annotated[str | None, Depends(_cookie)],
) -> Caller:
    found = credentials.authenticate(runtime.engine, request.headers.get("authorization"), session)
    if found is None:
        raise AuthError(UNAUTHENTICATED)
    return found


def actor(caller: Caller) -> str:
    """How log lines name a caller: the account behind a session, or the token itself."""
    if caller.kind == "session":
        return f"user:{caller.user_id}"
    return f"token:{caller.credential_id}"


class Require:
    """A route's one access rule: the least scope it needs, and whether only a browser
    session will do (API tokens never manage credentials).
    """

    def __init__(self, scope: Scope, *, session_only: bool = False) -> None:
        self.scope = scope
        self.session_only = session_only

    async def __call__(self, caller: Annotated[Caller, Depends(_caller)]) -> Caller:
        # Async so the actor is set in the request's own context, not a worker thread's copy.
        current_actor.set(actor(caller))
        if self.session_only and caller.kind != "session":
            raise ForbiddenError("only a signed-in browser session can do this")
        if caller.scope < self.scope:
            raise ForbiddenError(f"this needs the {self.scope.word} scope")
        return caller


ReadCaller = Annotated[Caller, Depends(Require(Scope.READ))]
RunCaller = Annotated[Caller, Depends(Require(Scope.RUN))]
AdminCaller = Annotated[Caller, Depends(Require(Scope.ADMIN))]
SessionCaller = Annotated[Caller, Depends(Require(Scope.READ, session_only=True))]
AdminSessionCaller = Annotated[Caller, Depends(Require(Scope.ADMIN, session_only=True))]


def client(request: Request) -> Client:
    return Client(
        request.client.host if request.client else "unknown",
        request.headers.get("user-agent"),
    )


def set_session_cookie(response: Response, request: Request, secret: str, remember: bool) -> None:
    _idle, absolute = credentials.lifetimes(remember)
    response.set_cookie(
        SESSION_COOKIE,
        secret,
        max_age=int(absolute.total_seconds()),
        path="/",
        secure=request.url.scheme == "https",
        httponly=True,
        samesite="strict",
    )


def clear_session_cookie(response: Response, request: Request) -> None:
    response.delete_cookie(
        SESSION_COOKIE,
        path="/",
        secure=request.url.scheme == "https",
        httponly=True,
        samesite="strict",
    )
