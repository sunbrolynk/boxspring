"""Browse, search and read the galleries whose metadata is in the database."""

# Standard library
from typing import Any

# Third party
from fastapi import APIRouter

# Internal
from app.api.deps import ReadCaller, RuntimeDep
from app.api.routes.galleries.schemas import Cursor, GalleryDetail, GalleryPage, Language, TagFilter
from app.api.schemas import PageLimit, RowId, Search
from app.services.galleries import catalog

router = APIRouter(prefix="/galleries")


@router.get("", response_model=GalleryPage)
def list_galleries(
    runtime: RuntimeDep,
    _caller: ReadCaller,
    q: Search = None,
    tag: TagFilter = None,
    language: Language = None,
    sort: catalog.Sort = "id",
    order: catalog.Order = "desc",
    limit: PageLimit = 50,
    cursor: Cursor = None,
) -> dict[str, Any]:
    return catalog.browse(
        runtime.engine,
        q=q,
        tags=tag or [],
        language=language,
        sort=sort,
        order=order,
        limit=limit,
        cursor=cursor,
    )


@router.get("/{gallery_id}", response_model=GalleryDetail)
def read_gallery(runtime: RuntimeDep, _caller: ReadCaller, gallery_id: RowId) -> dict[str, Any]:
    return catalog.gallery(runtime.engine, gallery_id)
