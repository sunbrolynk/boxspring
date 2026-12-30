"""GET /galleries/{id}/cover: a downloaded gallery's first page, from its cbz in the library."""

# Standard library
from typing import Annotated

# Third party
from fastapi import APIRouter, Header
from fastapi.responses import Response

# Internal
from app.api.deps import ReadCaller, RuntimeDep
from app.api.routes.covers.schemas import RESPONSES, GalleryId
from app.services.library.cover import read_cover as cover_of

# A cbz replaced in place can show its old cover for up to a day; covers rarely change.
CACHE = "private, max-age=86400"

router = APIRouter()


@router.get("/galleries/{gallery_id}/cover", response_class=Response, responses=RESPONSES)
def read_cover(
    runtime: RuntimeDep,
    _caller: ReadCaller,
    gallery_id: GalleryId,
    if_none_match: Annotated[str | None, Header()] = None,
) -> Response:
    cover = cover_of(runtime.engine, runtime.settings.current, gallery_id, if_none_match)
    headers = {"etag": cover.etag, "cache-control": CACHE}
    if cover.data is None:
        return Response(status_code=304, headers=headers)
    return Response(cover.data, media_type=cover.media_type, headers=headers)
