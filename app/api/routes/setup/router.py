"""POST /setup: create the first account with the one-time code from setup-code.txt."""

# Third party
from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictStr

# Internal
from app.api.deps import RuntimeDep, client, set_session_cookie

router = APIRouter()


class SetupBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: StrictStr = Field(max_length=64)
    username: StrictStr = Field(max_length=256)
    password: StrictStr = Field(max_length=1024)


@router.post("/setup", status_code=204)
def claim_setup(runtime: RuntimeDep, request: Request, body: SetupBody) -> Response:
    secret = runtime.claim_setup(body.code, body.username, body.password, client(request))
    response = Response(status_code=204)
    set_session_cookie(response, request, secret, remember=False)
    return response
