"""GET /health: is the database answering; no details, no login."""

# Third party
from fastapi import APIRouter
from fastapi.responses import JSONResponse

# Internal
from app import __version__
from app.api.deps import RuntimeDep

router = APIRouter()


@router.get("/health")
def health(runtime: RuntimeDep) -> JSONResponse:
    if runtime.healthy():
        return JSONResponse({"status": "ok", "version": __version__})
    return JSONResponse({"status": "unavailable"}, status_code=503)
