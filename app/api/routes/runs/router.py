"""Queue, list, cancel and read runs; ids come in the body, never as a server file path."""

# Standard library
from typing import Annotated, Any, Literal

# Third party
from fastapi import APIRouter, Query
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, StrictInt, StrictStr

# Internal
from app.api.deps import ReadCaller, RowId, RunCaller, RuntimeDep
from app.db.session import MAX_SQLITE_INTEGER

router = APIRouter(prefix="/runs")


class RunCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["metadata", "download"]
    ids: list[StrictInt] | None = None
    tags: list[StrictStr] | None = None
    overrides: dict[str, Any] = {}


@router.post("", status_code=201)
def create_run(runtime: RuntimeDep, _caller: RunCaller, body: RunCreate) -> dict[str, Any]:
    return runtime.enqueue(body.kind, body.ids, body.tags, body.overrides)


@router.get("")
def list_runs(
    runtime: RuntimeDep,
    _caller: ReadCaller,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    before: Annotated[int | None, Query(ge=1, le=MAX_SQLITE_INTEGER)] = None,
) -> dict[str, Any]:
    return {"runs": runtime.runs(limit, before)}


@router.get("/{run_id}")
def read_run(runtime: RuntimeDep, _caller: ReadCaller, run_id: RowId) -> dict[str, Any]:
    return runtime.run(run_id)


@router.post("/{run_id}/cancel")
def cancel_run(runtime: RuntimeDep, _caller: RunCaller, run_id: RowId) -> dict[str, Any]:
    return runtime.cancel(run_id)


@router.get("/{run_id}/log")
def read_log(
    runtime: RuntimeDep, _caller: ReadCaller, run_id: RowId, offset: Annotated[int, Query(ge=0)] = 0
) -> Response:
    data, next_offset = runtime.run_log(run_id, offset)
    return Response(
        data,
        media_type="text/plain; charset=utf-8",
        headers={"X-Log-Offset": str(next_offset)},
    )
