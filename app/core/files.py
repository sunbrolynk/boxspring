"""The one rule for files the app writes or removes: a plain entry of the kind wanted, or
nothing at all."""

# Standard library
import errno
import os
import stat
from collections.abc import Callable
from pathlib import Path


def plain_stat(path: Path, is_kind: Callable[[int], bool] = stat.S_ISREG) -> os.stat_result | None:
    """path's lstat when it is of the kind (a regular file unless told otherwise), None when
    nothing is there; FileExistsError for anything else, a link, junction or other reparse point
    included.

    lstat, so a link is in the way rather than followed.
    """
    try:
        found = path.lstat()
    except FileNotFoundError:
        return None
    reparse = getattr(found, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    if not is_kind(found.st_mode) or reparse:
        wanted = "folder" if is_kind is stat.S_ISDIR else "regular file"
        raise FileExistsError(errno.EEXIST, f"in the way and not a {wanted}", str(path))
    return found


def regular_or_absent(path: Path) -> bool:
    """True for a regular file, False when nothing is there; FileExistsError for anything else."""
    return plain_stat(path) is not None


def remove_regular(path: Path) -> None:
    """Unlink path when it is a regular file; absent is fine, anything else is refused."""
    if regular_or_absent(path):
        path.unlink()
