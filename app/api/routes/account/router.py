"""PUT /account/password: change the password; every other session of the account ends."""

# Third party
from fastapi import APIRouter, Request, Response

# Internal
from app.api.deps import RuntimeDep, SessionCaller, client, set_session_cookie
from app.api.routes.account.schemas import PasswordBody
from app.services.auth import accounts

router = APIRouter(prefix="/account")


@router.put("/password", status_code=204)
def change_password(
    runtime: RuntimeDep, request: Request, caller: SessionCaller, body: PasswordBody
) -> Response:
    secret, remember = accounts.change_password(
        runtime.engine,
        runtime.throttle,
        caller,
        body.current_password,
        body.new_password,
        client(request),
    )
    response = Response(status_code=204)
    set_session_cookie(response, request, secret, remember)
    return response
