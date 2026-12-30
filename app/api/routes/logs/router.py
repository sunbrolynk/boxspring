"""List, read, poll, download and delete the files in the log folder, by allowlisted name only.

Any signed-in caller can read every log; deleting one needs an admin's browser session.
"""

# Standard library
from typing import Any

# Third party
from fastapi import APIRouter
from fastapi.responses import PlainTextResponse, Response, StreamingResponse

# Internal
from app.api.deps import AdminSessionCaller, ReadCaller, RuntimeDep
from app.api.routes.logs.schemas import (
    Cursor,
    Level,
    LogLines,
    LogList,
    LogPath,
    TailBytes,
)
from app.api.schemas import Search
from app.services.logs import reader, retention

router = APIRouter(prefix="/logs")


@router.get("", response_model=LogList)
def list_logs(runtime: RuntimeDep, _caller: ReadCaller) -> dict[str, Any]:
    return reader.list_logs(runtime.settings.current.log_path, runtime.active_runs())


@router.get("/file", response_model=LogLines)
def read_log(
    runtime: RuntimeDep,
    _caller: ReadCaller,
    path: LogPath,
    tail_bytes: TailBytes = reader.DEFAULT_TAIL_BYTES,
    level: Level = None,
    q: Search = None,
    after: Cursor = None,
) -> dict[str, Any]:
    return reader.read_lines(
        runtime.settings.current.log_path,
        path,
        tail_bytes=tail_bytes,
        level=level,
        q=q,
        after=after,
    )


@router.get("/download", response_class=PlainTextResponse)
def download_log(runtime: RuntimeDep, _caller: ReadCaller, path: LogPath) -> StreamingResponse:
    filename, pieces = reader.download(runtime.settings.current.log_path, path)
    return StreamingResponse(
        pieces,
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.delete("/file", status_code=204)
def delete_log(runtime: RuntimeDep, _caller: AdminSessionCaller, path: LogPath) -> Response:
    retention.delete_log(runtime.settings.current.log_path, path, runtime.active_runs())
    return Response(status_code=204)
