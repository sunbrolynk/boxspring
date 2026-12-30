"""The account: password, two-factor sign-in and recovery codes.

Password changes, turning two-factor on or off and new codes end every session and hand back a
new one. None of these answers sets a Cache-Control, so Guard marks each no-store, and secrets
and codes shown once are never cached.
"""

# Standard library
from typing import Any

# Third party
from fastapi import APIRouter, Request, Response

# Internal
from app.api.deps import RuntimeDep, SessionCaller, client, set_session_cookie
from app.api.routes.account.schemas import (
    PasswordBody,
    RecoveryCodes,
    TwoFactorBody,
    TwoFactorSecret,
    TwoFactorState,
)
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


@router.get("/totp", response_model=TwoFactorState)
def two_factor_state(runtime: RuntimeDep, caller: SessionCaller) -> dict[str, Any]:
    return accounts.two_factor_state(runtime.engine, caller)


@router.post("/totp", response_model=TwoFactorSecret)
def start_two_factor(runtime: RuntimeDep, caller: SessionCaller) -> dict[str, str]:
    secret, uri = accounts.start_two_factor(runtime.engine, caller)
    return {"secret": secret, "otpauth_uri": uri}


@router.post("/totp/confirm", response_model=RecoveryCodes)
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


@router.post("/recovery-codes", response_model=RecoveryCodes)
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
