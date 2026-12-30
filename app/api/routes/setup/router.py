"""GET /setup: is setup still to do; POST /setup: create the first account with the one-time
code from setup-code.txt.
"""

# Standard library
from typing import Any

# Third party
from fastapi import APIRouter, Request, Response

# Internal
from app.api.deps import RuntimeDep, client, set_session_cookie
from app.api.routes.setup.schemas import SetupBody, SetupState
from app.services.auth.accounts import has_account

router = APIRouter()


@router.get("/setup", response_model=SetupState)
def setup_state(runtime: RuntimeDep) -> dict[str, Any]:
    # Public: a signed-out page request is already sent to /setup or /login on the same fact.
    return {"needed": not has_account(runtime.engine)}


@router.post("/setup", status_code=204)
def claim_setup(runtime: RuntimeDep, request: Request, body: SetupBody) -> Response:
    secret = runtime.claim_setup(body.code, body.username, body.password, client(request))
    response = Response(status_code=204)
    set_session_cookie(response, request, secret, remember=False)
    return response
