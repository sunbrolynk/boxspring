"""Where a gallery's files go: the cbz name, the LIBRARY_SPLIT folder and the work folder.

Names match what the Rust version wrote for ordinary titles. The extra removals change only
names Rust would have made unsafe. Truncation keeps whole code points, combining marks, ZWJ
sequences, skin-tone modifiers, tag sequences and flags together; Rust cut on full grapheme
clusters, so a name over 255 bytes can still differ when the cut falls inside a rarer cluster
such as decomposed Hangul jamo.
"""

# Standard library
import errno
import logging
import os
import re
import unicodedata
from pathlib import Path

# Internal
from app.core.files import LinkLoopError, resolves_inside
from app.core.logging import fields_text
from app.services.library import LibraryError
from app.services.nhentai.validation import MAX_DIGITS, is_gallery_id

log = logging.getLogger(__name__)

MAX_NAME_BYTES = 255
# Rust's set: the characters Windows forbids in file names, plus tab and newline.
RUST_FORBIDDEN = frozenset('\\/:*?"<>|\t\n')
# Also removed: other control characters and the bidi overrides that can disguise a name.
EXTRA_FORBIDDEN = re.compile("[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
ZWJ = "\u200d"
CBZ_NAME = re.compile(rf"([1-9][0-9]{{0,{MAX_DIGITS - 1}}}) .*\.cbz", re.DOTALL)


def _extends_cluster(char: str) -> bool:
    """True for characters that attach to the one before: marks, ZWJ, skin tones, tag chars."""
    code = ord(char)
    return (
        unicodedata.category(char) in ("Mn", "Mc", "Me")
        or char == ZWJ
        or 0x1F3FB <= code <= 0x1F3FF
        or 0xE0020 <= code <= 0xE007F
    )


def _is_regional_indicator(char: str) -> bool:
    return 0x1F1E6 <= ord(char) <= 0x1F1FF


def _splits_flag(title: str, end: int) -> bool:
    """True when end falls between the two regional indicators of one flag."""
    if not _is_regional_indicator(title[end]):
        return False
    run = 0
    while run < end and _is_regional_indicator(title[end - 1 - run]):
        run += 1
    return run % 2 == 1


def _truncate(title: str, budget: int) -> str:
    """The longest start of title within budget UTF-8 bytes that keeps the clusters above whole."""
    end = len(title.encode()[:budget].decode("utf-8", "ignore"))
    while 0 < end < len(title) and (
        _extends_cluster(title[end]) or title[end - 1] == ZWJ or _splits_flag(title, end)
    ):
        end -= 1
    return title[:end]


def cbz_name(gallery_id: int, title: str) -> str:
    """`{id} {title}.cbz` with forbidden characters removed first, then cut to 255 bytes."""
    title = "".join(char for char in title if char not in RUST_FORBIDDEN)
    title = EXTRA_FORBIDDEN.sub("", title)
    budget = MAX_NAME_BYTES - len(f"{gallery_id} .cbz".encode())
    if len(title.encode()) > budget:
        title = _truncate(title, budget)
    name = f"{gallery_id} {title}.cbz"
    if name != os.path.basename(name) or "\\" in name or len(name.encode()) > MAX_NAME_BYTES:
        raise LibraryError(f"gallery {gallery_id}: no safe file name could be built")
    return name


def split_folder(library: Path, gallery_id: int, split: int) -> Path:
    """The LIBRARY_SPLIT folder: the library itself, `{id}`, or `{lo}~{hi}`."""
    if split == 0:
        return library
    if split == 1:
        return library / str(gallery_id)
    low = gallery_id // split * split
    return library / f"{low}~{low + split - 1}"


def check_contained(library: Path, folder: Path, *, follow_symlinks: bool = True) -> None:
    """Refuse folder when its path leaves the library, or it hits a symlink loop.

    With follow_symlinks, folders inside the library may be symlinks the user made, to another
    disk for example, so the path is normalised without following them. Without it, the
    symlinks are followed and the real folder must be inside the real library. Files are never
    written through one, and a cbz is built in its own folder, so the final move never crosses
    disks.
    """
    try:
        inside = (
            Path(os.path.normpath(folder)).is_relative_to(library)
            if follow_symlinks
            else resolves_inside(folder, library)
        )
    except LinkLoopError:
        raise LibraryError(
            f"{folder} goes through a symlink loop; refusing to write there"
        ) from None
    if not inside:
        raise LibraryError(f"{folder} leads outside the library {library}; refusing to write there")
    try:
        folder.stat()
    except FileNotFoundError:
        return
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise LibraryError(
                f"{folder} goes through a symlink loop; refusing to write there"
            ) from None
        raise


def contained_folder(library: Path, folder: Path, *, follow_symlinks: bool = True) -> Path:
    """Create folder, also through symlinked folders; a folder or a symlink to one is accepted.

    A file, a symlink to a file or a dangling symlink in its place raises FileExistsError.
    """
    check_contained(library, folder, follow_symlinks=follow_symlinks)
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def work_folder(library: Path, gallery_id: int, *, follow_symlinks: bool = True) -> Path:
    """`{library}/{id}`, where pages are written; may be a symlinked folder."""
    return contained_folder(library, library / str(gallery_id), follow_symlinks=follow_symlinks)


def existing_cbz(folder: Path, gallery_id: int) -> Path | None:
    """Any `{id} *.cbz` already in folder, whatever its title, so renames never duplicate.

    A symlink to a regular file counts, as it did for Rust; it is skipped, never written.
    """
    prefix = f"{gallery_id} "
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if entry.name.startswith(prefix) and entry.name.endswith(".cbz"):
                    if not entry.is_file():
                        raise FileExistsError(
                            errno.EEXIST, "in the way and not a regular file", entry.path
                        )
                    return Path(entry.path)
    except FileNotFoundError:
        return None
    return None


def indexable_cbz_id(name: str) -> int | None:
    """The gallery id of a `{id} {title}.cbz` name the library index may store: UTF-8, with no
    character Rust removed and no NUL, so it can never change the path it is joined to.

    Stricter than existing_cbz on purpose: a download still skips a hand-named `{id} a:b.cbz`,
    as Rust did, but it is not indexed.
    """
    match = CBZ_NAME.fullmatch(name)
    if match is None or "\x00" in name or any(char in RUST_FORBIDDEN for char in name):
        return None
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return None
    gallery_id = int(match[1])
    return gallery_id if is_gallery_id(gallery_id) else None


def warn_rust_files_beside(library: Path) -> None:
    """Warn when a Rust LIBRARY_PATH without a trailing slash left galleries next to the library.

    Rust joined the path and the file name as text, so `/library` gave `/library300000 x.cbz`.
    """
    if not library.name or not library.parent.is_dir():
        return
    pattern = re.compile(re.escape(library.name) + r"\d+( .*\.cbz|~\d+)?")
    try:
        with os.scandir(library.parent) as entries:
            strays = [entry.name for entry in entries if pattern.fullmatch(entry.name)]
    except OSError as error:
        log.info("folder beside the library not checked for Rust files reason=%s", error.strerror)
        return
    if strays:
        names, values = fields_text({"library": library, "example": strays[0]})
        log.warning(
            "found %d galleries or folders beside the library, left by a LIBRARY_PATH without "
            "a trailing slash; move them into the library or they are downloaded again" + names,
            len(strays),
            *values,
        )
