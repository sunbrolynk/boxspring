"""Queue, list, cancel and read runs; ids come in the body, never as a server file path."""

# Standard library
from typing import Any

# Third party
from fastapi import APIRouter
from fastapi.responses import PlainTextResponse, Response

# Internal
from app.api.deps import ReadCaller, RunCaller, RuntimeDep
from app.api.routes.runs.schemas import (
    AfterPosition,
    BeforeId,
    ItemStatusFilter,
    KindFilter,
    LogOffset,
    Run,
    RunCreate,
    RunGalleryPage,
    RunPage,
    StatusFilter,
)
from app.api.schemas import PageLimit, RowId

router = APIRouter(prefix="/runs")


def _words(listed: str | None) -> list[str] | None:
    return None if listed is None else listed.split(",")


@router.post("", status_code=201, response_model=Run)
def create_run(runtime: RuntimeDep, _caller: RunCaller, body: RunCreate) -> dict[str, Any]:
    return runtime.enqueue(body.kind, body.ids, body.tags, body.overrides)


@router.get("", response_model=RunPage)
def list_runs(
    runtime: RuntimeDep,
    _caller: ReadCaller,
    limit: PageLimit = 50,
    before: BeforeId = None,
    status: StatusFilter = None,
    kind: KindFilter = None,
) -> dict[str, Any]:
    return runtime.runs(limit, before, _words(status), kind)


@router.get("/{run_id}", response_model=Run)
def read_run(runtime: RuntimeDep, _caller: ReadCaller, run_id: RowId) -> dict[str, Any]:
    return runtime.run(run_id)


@router.get("/{run_id}/galleries", response_model=RunGalleryPage)
def list_run_galleries(
    runtime: RuntimeDep,
    _caller: ReadCaller,
    run_id: RowId,
    status: ItemStatusFilter = None,
    limit: PageLimit = 50,
    after_position: AfterPosition = None,
) -> dict[str, Any]:
    return runtime.run_galleries(run_id, _words(status), limit, after_position)


@router.post("/{run_id}/cancel", response_model=Run)
def cancel_run(runtime: RuntimeDep, _caller: RunCaller, run_id: RowId) -> dict[str, Any]:
    return runtime.cancel(run_id)


@router.get("/{run_id}/log", response_class=PlainTextResponse)
def read_run_log(
    runtime: RuntimeDep, _caller: ReadCaller, run_id: RowId, offset: LogOffset = 0
) -> Response:
    data, next_offset = runtime.run_log(run_id, offset)
    return Response(
        data,
        media_type="text/plain; charset=utf-8",
        headers={"X-Log-Offset": str(next_offset)},
    )
