"""GET /system: version, log folder, uptime and the API key's state, never the key."""

# Standard library
from typing import Any

# Third party
from fastapi import APIRouter

# Internal
from app.api.deps import RuntimeDep

router = APIRouter()


@router.get("/system")
def system(runtime: RuntimeDep) -> dict[str, Any]:
    return runtime.system()
