"""The one rule for files the app writes or removes: a plain entry of the kind wanted, or
nothing at all; and the one for the web interface's files: inside their folder once links are
followed."""

# Standard library
import errno
import logging
import os
import stat
from collections.abc import Callable
from pathlib import Path

# Internal
from app.core.logging import budgeted, log_failure

log = logging.getLogger(__name__)
LINK_OUT = "served link out of its folder"

# A reparse point that stands in for another path (a link or junction); cloud placeholders,
# compressed and deduplicated files carry other tags and are ordinary files.
_NAME_SURROGATE = 0x20000000


def plain_stat(path: Path, is_kind: Callable[[int], bool] = stat.S_ISREG) -> os.stat_result | None:
    """path's lstat when it is of the kind (a regular file unless told otherwise), None when
    nothing is there; FileExistsError for anything else, a link or junction included.

    lstat, so a link is in the way rather than followed.
    """
    try:
        found = path.lstat()
    except FileNotFoundError:
        return None
    reparse = getattr(found, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    linked = reparse and getattr(found, "st_reparse_tag", 0) & _NAME_SURROGATE
    if not is_kind(found.st_mode) or linked:
        wanted = "folder" if is_kind is stat.S_ISDIR else "regular file"
        raise FileExistsError(errno.EEXIST, f"in the way and not a {wanted}", str(path))
    return found


class LinkLoopError(Exception):
    """A path goes through links that lead back to themselves."""


def resolves_inside(path: Path, folder: Path) -> bool:
    """True when path, with every link followed, lands in folder or below it.

    LinkLoopError when path or folder goes through a link loop.
    """
    try:
        return path.resolve().is_relative_to(folder.resolve())
    except RuntimeError:
        raise LinkLoopError(f"{path} goes through a symlink loop") from None


def file_inside(folder: Path, relative: str) -> Path | None:
    """folder/relative with every link followed, when that is a regular file in folder or below;
    None when it is not, or the name could not be a file there at all.

    A link there that leads out of folder, or loops, is None with a budgeted warning: the file
    is present but not served. Any other failure to look is logged and raised.
    """
    path = folder / relative
    if not Path(os.path.normpath(path)).is_relative_to(os.path.normpath(folder)):
        return None
    try:
        if not resolves_inside(path, folder):
            budgeted(log, LINK_OUT, "not served: %s is a link leading out of %s", path, folder)
            return None
        return path.resolve() if path.is_file() else None
    except LinkLoopError:
        budgeted(log, LINK_OUT, "not served: %s goes through a link loop", path)
        return None
    except ValueError:
        return None
    except OSError as error:
        if error.errno in (errno.ENAMETOOLONG, errno.EINVAL):
            return None
        log_failure(log, "could not look for a file to serve", error, folder=folder)
        raise


def regular_or_absent(path: Path) -> bool:
    """True for a regular file, False when nothing is there; FileExistsError for anything else."""
    return plain_stat(path) is not None


def remove_regular(path: Path) -> None:
    """Unlink path when it is a regular file; absent is fine, anything else is refused."""
    if regular_or_absent(path):
        path.unlink()
