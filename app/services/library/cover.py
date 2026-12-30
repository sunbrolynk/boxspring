"""A downloaded gallery's cover: its first page, read from the cbz the library index points at.

Only the names a first page can have are looked up, never a name taken from the archive. Only
a stored or deflated first page is read, and no more than MAX_IMAGE_BYTES of it is unpacked.
"""

# Standard library
import errno
import logging
import os
import stat
import zipfile
import zlib
from dataclasses import dataclass

# Third party
from sqlalchemy import Engine

# Internal
from app.core.config import Settings
from app.core.logging import budgeted, log_failure
from app.services.library.index import library_file, library_items
from app.services.library.pages import header_ok, page_name
from app.services.nhentai.client import HEADER_BYTES, MAX_IMAGE_BYTES

log = logging.getLogger(__name__)

# The types a page can be, from its extension; never guessed from the bytes or the platform.
MEDIA_TYPES = {"jpg": "image/jpeg", "png": "image/png", "gif": "image/gif", "webp": "image/webp"}
UNREADABLE = "cover not read"
# What zipfile and its decoder raise for a damaged archive. RuntimeError covers
# NotImplementedError and ValueError covers UnicodeDecodeError; EOFError comes from a cbz cut
# short while it is read.
UNREADABLE_ERRORS = (
    zipfile.BadZipFile,
    zlib.error,
    RuntimeError,
    ValueError,
    EOFError,
    OSError,
)
# The methods a cbz is written with. zipfile's bzip2 and lzma decoders take no output limit,
# so a small file could unpack without bound; those are refused before a decoder is asked.
UNPACKED = frozenset({zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED})
# Where the platform has them: O_NOFOLLOW refuses a cbz swapped for a link after the check,
# O_NONBLOCK keeps one swapped for a FIFO from holding a worker thread.
_OPEN_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_BINARY", 0)
)


class NotInLibraryError(Exception):
    """The gallery has no indexed cbz, or the file is gone or not one the library serves."""

    code = "NOT_IN_LIBRARY"


class NoCoverError(Exception):
    """The cbz is there but holds no first page that can be served."""

    code = "NO_COVER"


@dataclass(frozen=True)
class Cover:
    """etag names this version of the cbz; data is None when the caller already has it."""

    etag: str
    media_type: str
    data: bytes | None


def _matches(if_none_match: str | None, etag: str) -> bool:
    if if_none_match is None:
        return False
    tags = [tag.strip().removeprefix("W/") for tag in if_none_match.split(",")]
    return "*" in tags or etag in tags


def _first_page(archive: zipfile.ZipFile, gallery_id: int, size: int) -> tuple[str, bytes]:
    for ext, media_type in MEDIA_TYPES.items():
        try:
            info = archive.getinfo(page_name(gallery_id, 1, ext))
        except KeyError:
            continue
        if info.compress_type not in UNPACKED:
            raise NoCoverError(f"gallery {gallery_id}'s first page uses an unknown compression")
        if not 0 <= info.header_offset < size:
            raise NoCoverError(f"gallery {gallery_id}'s first page lies outside the cbz")
        with archive.open(info) as member:
            # Bounded by the read, not the declared size, which the archive can forge.
            data = member.read(MAX_IMAGE_BYTES + 1)
        if len(data) > MAX_IMAGE_BYTES:
            raise NoCoverError(f"gallery {gallery_id}'s first page is over {MAX_IMAGE_BYTES} bytes")
        if not header_ok(ext)(data[:HEADER_BYTES]):
            raise NoCoverError(f"gallery {gallery_id}'s first page is not a {ext} image")
        return media_type, data
    raise NoCoverError(f"gallery {gallery_id}'s cbz has no first page")


def read_cover(
    engine: Engine, settings: Settings, gallery_id: int, if_none_match: str | None = None
) -> Cover:
    """The cover of gallery_id's cbz, or only its etag when if_none_match already names it.

    NotInLibraryError when the gallery has no cbz the library serves, NoCoverError when the
    cbz has no first page to show.
    """
    with engine.connect() as connection:
        item = library_items(connection, [gallery_id]).get(gallery_id)
    path = None
    if item is not None:
        path = library_file(
            settings.library_path, item, follow_symlinks=settings.follow_folder_symlinks
        )
    if path is None:
        raise NotInLibraryError(f"gallery {gallery_id} is not in the library")
    try:
        descriptor = os.open(path, _OPEN_FLAGS)
    except OSError as error:
        if isinstance(error, FileNotFoundError) or error.errno == errno.ELOOP:
            raise NotInLibraryError(f"gallery {gallery_id} is not in the library") from None
        raise
    with os.fdopen(descriptor, "rb") as file:
        found = os.fstat(file.fileno())
        if not stat.S_ISREG(found.st_mode):
            raise NotInLibraryError(f"gallery {gallery_id} is not in the library")
        etag = f'"{found.st_size}-{found.st_mtime_ns}"'
        if _matches(if_none_match, etag):
            return Cover(etag, "", None)
        try:
            with zipfile.ZipFile(file) as archive:
                media_type, data = _first_page(archive, gallery_id, found.st_size)
        except NoCoverError as error:
            budgeted(log, UNREADABLE, "%s id=%d reason=%s", UNREADABLE, gallery_id, error)
            raise
        except UNREADABLE_ERRORS as error:
            # zipfile hides a disk error behind BadZipFile, a decoder's OSError has no errno, and
            # EINVAL is a seek the archive asked for; only the disk's own errors stay a 500.
            cause = error if isinstance(error, OSError) else error.__context__
            if isinstance(cause, OSError) and cause.errno not in (None, errno.EINVAL):
                log_failure(log, "cover read failed", cause, id=gallery_id)
                raise
            budgeted(
                log,
                UNREADABLE,
                "%s id=%d error_type=%s error=%s",
                UNREADABLE,
                gallery_id,
                type(error).__name__,
                error,
            )
            raise NoCoverError(f"gallery {gallery_id}'s cbz could not be read") from None
    return Cover(etag, media_type, data)
