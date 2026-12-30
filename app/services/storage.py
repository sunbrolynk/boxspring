"""How full the disks under the library, the database and the logs are, and what the library
index holds; no path is given, so the answer says which roots share a disk instead.
"""

# Standard library
import logging
import os
import shutil
from typing import Any

# Third party
from sqlalchemy import Engine, func, select

# Internal
from app.core.config import Settings
from app.core.logging import budgeted
from app.db.app_models import AppLibraryItem

log = logging.getLogger(__name__)

UNREAD = "storage not read"


def storage(engine: Engine, settings: Settings) -> dict[str, Any]:
    """Each root's total, used and free bytes, null when its folder cannot be read, and
    same_as naming an earlier root on the same file system, so it is counted once.
    """
    roots: list[dict[str, Any]] = []
    devices: dict[int, str] = {}
    for name, folder in (
        ("library", settings.library_path),
        ("database", settings.database_path.parent),
        ("logs", settings.log_path),
    ):
        try:
            usage = shutil.disk_usage(folder)
            device = os.stat(folder).st_dev
        except OSError as error:
            budgeted(
                log,
                UNREAD,
                "%s root=%s error_type=%s error=%s",
                UNREAD,
                name,
                type(error).__name__,
                error.strerror,
            )
            roots.append({"name": name, "total": None, "used": None, "free": None, "same_as": None})
            continue
        first = devices.setdefault(device, name)
        roots.append(
            {
                "name": name,
                "total": usage.total,
                "used": usage.used,
                "free": usage.free,
                "same_as": None if first == name else first,
            }
        )
    with engine.connect() as connection:
        galleries, size = connection.execute(
            select(func.count(), func.coalesce(func.sum(AppLibraryItem.bytes), 0))
        ).one()
    return {"roots": roots, "library": {"galleries": galleries, "bytes": size}}
