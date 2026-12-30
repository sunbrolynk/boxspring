"""Domain errors to HTTP answers, in one place, and how the OpenAPI document describes them;
no answer ever echoes what was sent.
"""

# Standard library
import logging
from typing import Any

# Third party
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import TypeAdapter
from sqlalchemy.exc import SQLAlchemyError

# Internal
from app.api.schemas import ErrorBody
from app.core.config import ConfigError
from app.core.logging import current_op, log_failure
from app.services.auth.errors import (
    AccountExistsError,
    AuthError,
    BusyError,
    ForbiddenError,
    NoAccountError,
    RuleError,
    SetupClosedError,
    ThrottledError,
    TwoFactorStateError,
)
from app.services.galleries.catalog import CursorError, GalleryNotFoundError
from app.services.library.cover import NoCoverError, NotInLibraryError
from app.services.logs.names import LogNotFoundError
from app.services.logs.retention import LogAccessError, LogInUseError
from app.services.runs.spec import TooManyIdsError
from app.services.runtime import NotFoundError, QueueFullError, RunStateError
from app.services.settings import SettingLockedError

log = logging.getLogger(__name__)

DATABASE_BUSY: ErrorBody = {
    "detail": "the database is busy or unavailable; try again",
    "code": "DATABASE_BUSY",
}
SCHEMAS = "#/components/schemas/"
# FastAPI documents the fields its own 422 answer has; _validation_error sends only these.
VALIDATION_FIELDS = ("loc", "msg", "type")
REFUSAL = (
    "Refused. Every 4xx answer has this body, a 422 for a request that does not match its "
    "schema excepted; not every route can answer every 4xx status. A Host name the server "
    "does not answer to gets a plain-text 400 instead."
)

STATUSES: dict[type[Exception], int] = {
    ConfigError: 422,
    SettingLockedError: 409,
    NotFoundError: 404,
    QueueFullError: 409,
    RunStateError: 409,
    TooManyIdsError: 413,
    AuthError: 401,
    ForbiddenError: 403,
    ThrottledError: 429,
    BusyError: 503,
    RuleError: 422,
    AccountExistsError: 409,
    NoAccountError: 409,
    SetupClosedError: 404,
    TwoFactorStateError: 409,
    LogNotFoundError: 404,
    LogInUseError: 409,
    LogAccessError: 500,
    NotInLibraryError: 404,
    NoCoverError: 404,
    GalleryNotFoundError: 404,
    CursorError: 422,
}


def _refuse_operation(reason: str) -> None:
    op = current_op.get()
    if op is not None:
        op.refused(reason)


def _validation_error(_request: Request, error: Exception) -> JSONResponse:
    # The reason names no field: an unexpected field's name is whatever was sent.
    _refuse_operation("invalid request")
    # FastAPI's default answer repeats the input, which could be an API key.
    items = error.errors() if isinstance(error, RequestValidationError) else []
    detail = [
        {"loc": list(item.get("loc", ())), "msg": item.get("msg"), "type": item.get("type")}
        for item in items
    ]
    return JSONResponse({"detail": detail}, status_code=422)


def _domain_error(_request: Request, error: Exception) -> JSONResponse:
    status = next(code for kind, code in STATUSES.items() if isinstance(error, kind))
    if status < 500:
        _refuse_operation(str(error))
    headers: dict[str, str] | None = getattr(error, "headers", None)
    body: ErrorBody = {"detail": str(error)}
    # A machine-readable word beside the message, such as CODE_REQUIRED for a sign-in form.
    if code := getattr(error, "code", None):
        body["code"] = code
    return JSONResponse(body, status_code=status, headers=headers)


def _database_error(request: Request, error: Exception) -> JSONResponse:
    # The engine hides bound values, so the logged text holds no setting value or key.
    log_failure(log, "request failed on the database", error, path=request.url.path)
    return JSONResponse(DATABASE_BUSY, status_code=503)


def install(app: FastAPI) -> None:
    app.add_exception_handler(RequestValidationError, _validation_error)
    for kind in STATUSES:
        app.add_exception_handler(kind, _domain_error)
    app.add_exception_handler(SQLAlchemyError, _database_error)


def document(schema: dict[str, Any]) -> dict[str, Any]:
    """schema with the refusals described: ErrorBody for every 4xx, and a 422 either list of
    problems or an ErrorBody, as the handlers above send them.
    """
    components = schema.setdefault("components", {}).setdefault("schemas", {})
    components["ErrorBody"] = TypeAdapter(ErrorBody).json_schema()
    error_body = {"$ref": SCHEMAS + "ErrorBody"}
    shown = components["ValidationError"]["properties"]
    components["ValidationError"]["properties"] = {name: shown[name] for name in VALIDATION_FIELDS}
    for operation in (op for path in schema["paths"].values() for op in path.values()):
        responses = operation["responses"]
        responses["4XX"] = {
            "description": REFUSAL,
            "content": {"application/json": {"schema": error_body}},
        }
        if "422" in responses:
            invalid = {"$ref": SCHEMAS + "HTTPValidationError"}
            responses["422"]["content"]["application/json"]["schema"] = {
                "anyOf": [invalid, error_body]
            }
    return schema
