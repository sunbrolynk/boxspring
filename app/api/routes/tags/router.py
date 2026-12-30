"""Tag names with how many stored galleries carry each, for facets and lookups."""

# Standard library
from typing import Any

# Third party
from fastapi import APIRouter

# Internal
from app.api.deps import ReadCaller, RuntimeDep
from app.api.routes.tags.schemas import TagList, TypeFilter
from app.api.schemas import PageLimit, Search
from app.services.galleries import catalog

router = APIRouter(prefix="/tags")


@router.get("", response_model=TagList)
def list_tags(
    runtime: RuntimeDep,
    _caller: ReadCaller,
    kind: TypeFilter = None,
    q: Search = None,
    limit: PageLimit = 50,
) -> dict[str, Any]:
    return catalog.tag_counts(runtime.engine, kind=kind, q=q, limit=limit)
