"""Queue, list, cancel and read runs; ids come in the body, never as a server file path."""

# Standard library
from typing import Any

# Third party
from fastapi import APIRouter
from fastapi.responses import Response

# Internal
from app.api.deps import ReadCaller, RunCaller, RuntimeDep
from app.api.routes.runs.schemas import BeforeId, LogOffset, PageLimit, RunCreate
from app.api.schemas import RowId

router = APIRouter(prefix="/runs")


@router.post("", status_code=201)
def create_run(runtime: RuntimeDep, _caller: RunCaller, body: RunCreate) -> dict[str, Any]:
    return runtime.enqueue(body.kind, body.ids, body.tags, body.overrides)


@router.get("")
def list_runs(
    runtime: RuntimeDep,
    _caller: ReadCaller,
    limit: PageLimit = 50,
    before: BeforeId = None,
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
    runtime: RuntimeDep, _caller: ReadCaller, run_id: RowId, offset: LogOffset = 0
) -> Response:
    data, next_offset = runtime.run_log(run_id, offset)
    return Response(
        data,
        media_type="text/plain; charset=utf-8",
        headers={"X-Log-Offset": str(next_offset)},
    )
