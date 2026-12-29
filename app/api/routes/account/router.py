"""The account: change the password and manage two-factor sign-in and its recovery codes.

Every change here ends the account's other sessions and hands back a new one. The Guard
middleware marks every answer no-store, so the secret and codes shown once are never cached.
"""

# Standard library
from typing import Any

# Third party
from fastapi import APIRouter, Request, Response

# Internal
from app.api.deps import RuntimeDep, SessionCaller, client, set_session_cookie
from app.api.routes.account.schemas import PasswordBody, TwoFactorBody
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
        body.code,
    )
    response = Response(status_code=204)
    set_session_cookie(response, request, secret, remember)
    return response


@router.get("/totp")
def two_factor_state(runtime: RuntimeDep, caller: SessionCaller) -> dict[str, Any]:
    return accounts.two_factor_state(runtime.engine, caller)


@router.post("/totp")
def start_two_factor(runtime: RuntimeDep, caller: SessionCaller) -> dict[str, str]:
    secret, uri = accounts.start_two_factor(runtime.engine, caller)
    return {"secret": secret, "otpauth_uri": uri}


@router.post("/totp/confirm")
def confirm_two_factor(
    runtime: RuntimeDep,
    request: Request,
    caller: SessionCaller,
    body: TwoFactorBody,
    response: Response,
) -> dict[str, list[str]]:
    codes, secret, remember = accounts.confirm_two_factor(
        runtime.engine,
        runtime.throttle,
        caller,
        body.current_password,
        body.code,
        client(request),
    )
    set_session_cookie(response, request, secret, remember)
    return {"recovery_codes": codes}


@router.post("/totp/disable", status_code=204)
def disable_two_factor(
    runtime: RuntimeDep, request: Request, caller: SessionCaller, body: TwoFactorBody
) -> Response:
    secret, remember = accounts.disable_two_factor(
        runtime.engine,
        runtime.throttle,
        caller,
        body.current_password,
        body.code,
        client(request),
    )
    response = Response(status_code=204)
    set_session_cookie(response, request, secret, remember)
    return response


@router.post("/recovery-codes")
def replace_recovery_codes(
    runtime: RuntimeDep,
    request: Request,
    caller: SessionCaller,
    body: TwoFactorBody,
    response: Response,
) -> dict[str, list[str]]:
    codes, secret, remember = accounts.replace_recovery_codes(
        runtime.engine,
        runtime.throttle,
        caller,
        body.current_password,
        body.code,
        client(request),
    )
    set_session_cookie(response, request, secret, remember)
    return {"recovery_codes": codes}
