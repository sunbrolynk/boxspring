"""Domain errors to HTTP answers, in one place; no answer ever echoes what was sent."""

# Standard library
import logging

# Third party
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError

# Internal
from app.core.config import ConfigError
from app.core.logging import log_failure
from app.services.runs.spec import TooManyIdsError
from app.services.runtime import NotFoundError, QueueFullError, RunStateError
from app.services.settings import SettingLockedError

log = logging.getLogger(__name__)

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


def _database_error(request: Request, error: Exception) -> JSONResponse:
    # The engine hides bound values, so the logged text holds no setting value or key.
    log_failure(log, "request failed on the database", error, path=request.url.path)
    return JSONResponse(
        {"detail": "the database is busy or unavailable; try again"}, status_code=503
    )


def install(app: FastAPI) -> None:
    app.add_exception_handler(RequestValidationError, _validation_error)
    for kind in STATUSES:
        app.add_exception_handler(kind, _domain_error)
    app.add_exception_handler(SQLAlchemyError, _database_error)
