"""GET /storage: how full the library, database and log disks are, and the library's size."""

# Standard library
from typing import Any

# Third party
from fastapi import APIRouter

# Internal
from app.api.deps import ReadCaller, RuntimeDep
from app.api.routes.storage.schemas import Storage
from app.services.storage import storage

router = APIRouter()


@router.get("/storage", response_model=Storage)
def read_storage(runtime: RuntimeDep, _caller: ReadCaller) -> dict[str, Any]:
    return storage(runtime.engine, runtime.settings.current)
