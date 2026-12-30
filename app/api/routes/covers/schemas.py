"""The cover route's path value and how its image answer is documented."""

# Standard library
from typing import Annotated, Any

# Third party
from fastapi import Path

# Internal
from app.services.library.cover import MEDIA_TYPES
from app.services.nhentai.validation import MAX_ID

GalleryId = Annotated[int, Path(ge=1, le=MAX_ID)]
IMAGE = {"schema": {"type": "string", "format": "binary"}}
RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "The first page of the gallery's cbz.",
        "content": {media_type: IMAGE for media_type in MEDIA_TYPES.values()},
    },
    304: {"description": "The If-None-Match header already names this cover."},
}
