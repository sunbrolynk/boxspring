"""Domain errors to HTTP answers, in one place; no answer ever echoes what was sent."""

# Standard library
import math

# Third party
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

# Internal
from app.core.config import ConfigError
from app.services.nhentai.client import PacingWaitError
from app.services.runtime import NotFoundError, QueueFullError, RunStateError, TooManyIdsError
from app.services.settings import SettingLockedError

STATUSES: dict[type[Exception], int] = {
    ConfigError: 422,
    SettingLockedError: 409,
    NotFoundError: 404,
    QueueFullError: 409,
    RunStateError: 409,
    TooManyIdsError: 413,
}


def _validation_error(_request: Request, error: Exception) -> JSONResponse:
    # FastAPI's default answer repeats the input, which could be an API key.
    items = error.errors() if isinstance(error, RequestValidationError) else []
    detail = [
        {"loc": list(item.get("loc", ())), "msg": item.get("msg"), "type": item.get("type")}
        for item in items
    ]
    return JSONResponse({"detail": detail}, status_code=422)


def _domain_error(_request: Request, error: Exception) -> JSONResponse:
    status = next(code for kind, code in STATUSES.items() if isinstance(error, kind))
    return JSONResponse({"detail": str(error)}, status_code=status)


def _pacing_wait(_request: Request, error: Exception) -> JSONResponse:
    retry_after = error.retry_after if isinstance(error, PacingWaitError) else 60.0
    return JSONResponse(
        {"detail": "nhentai's rate limit is busy; try again later"},
        status_code=503,
        headers={"Retry-After": str(math.ceil(retry_after))},
    )


def install(app: FastAPI) -> None:
    app.add_exception_handler(RequestValidationError, _validation_error)
    for kind in STATUSES:
        app.add_exception_handler(kind, _domain_error)
    app.add_exception_handler(PacingWaitError, _pacing_wait)
