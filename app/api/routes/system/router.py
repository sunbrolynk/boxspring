"""GET /system: version, log folder, uptime, time zone and the API key's state, never the key;
and the OpenAPI schema, which needs a credential like every other route.
"""

# Standard library
from typing import Any

# Third party
from fastapi import APIRouter, Request

# Internal
from app.api.deps import ReadCaller, RuntimeDep
from app.api.routes.system.schemas import SystemInfo

router = APIRouter()


@router.get("/system", response_model=SystemInfo)
def system(runtime: RuntimeDep, _caller: ReadCaller) -> dict[str, Any]:
    return runtime.system()


@router.get("/openapi.json", include_in_schema=False)
def openapi(request: Request, _caller: ReadCaller) -> dict[str, Any]:
    schema: dict[str, Any] = request.app.openapi()
    return schema
