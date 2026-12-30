"""The library index: app_library_item says which galleries have a cbz in the library and where.

A row is written when a download saves or skips a gallery, and `library scan` reconciles the
rows with the files. The file is always the truth: every read checks it again, and a row
whose file is gone or no longer a plain file inside the library is treated as absent.
"""

# Standard library
import errno
import logging
import os
import re
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

# Third party
from sqlalchemy import Connection, Engine, bindparam, delete, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import SQLAlchemyError

# Internal
from app.core.config import Settings
from app.core.files import plain_stat
from app.core.logging import budgeted, log_failure
from app.db.app_models import AppLibraryItem, as_text, utc_now
from app.db.session import write
from app.services.library import LibraryError
from app.services.library.paths import RUST_FORBIDDEN, check_contained, split_folder
from app.services.nhentai.validation import MAX_DIGITS, is_gallery_id

log = logging.getLogger(__name__)

BATCH = 500
REFUSED = "library file refused"
_COLUMNS = AppLibraryItem.__table__.c
_CBZ = re.compile(rf"([1-9][0-9]{{0,{MAX_DIGITS - 1}}}) .*\.cbz", re.DOTALL)
_FOLDER = re.compile(rf"(0|[1-9][0-9]{{0,{MAX_DIGITS - 1}}})(?:~([1-9][0-9]{{0,{MAX_DIGITS}}}))?")


@dataclass(frozen=True)
class LibraryItem:
    """One app_library_item row that has the expected types; relpath is not yet checked."""

    gallery_id: int
    relpath: str
    bytes: int
    mtime_ns: int
    saved_run_id: int | None
    saved_at: str


@dataclass(frozen=True)
class _Found:
    gallery_id: int
    relpath: str
    bytes: int
    mtime_ns: int


def _cbz_id(name: str) -> int | None:
    """The id of a `{id} {title}.cbz` name with nothing in it that could change the path."""
    match = _CBZ.fullmatch(name)
    if match is None or "\x00" in name or any(char in RUST_FORBIDDEN for char in name):
        return None
    gallery_id = int(match[1])
    return gallery_id if is_gallery_id(gallery_id) else None


def _folder_ids(name: str) -> range | None:
    """The ids a LIBRARY_SPLIT folder holds: `{id}` holds one, `{lo}~{hi}` holds lo to hi."""
    match = _FOLDER.fullmatch(name)
    if match is None:
        return None
    low = int(match[1])
    high = low if match[2] is None else int(match[2])
    return range(low, high + 1) if low <= high else None


def _shape_ok(gallery_id: int, relpath: str) -> bool:
    """True when relpath is where some LIBRARY_SPLIT layout puts gallery_id's cbz."""
    *folders, name = relpath.split("/")
    if _cbz_id(name) != gallery_id or len(folders) > 1:
        return False
    return not folders or gallery_id in (_folder_ids(folders[0]) or ())


def _item(row: dict[str, object]) -> LibraryItem | None:
    gallery_id, relpath, size, mtime_ns = (
        row["gallery_id"],
        row["relpath"],
        row["bytes"],
        row["mtime_ns"],
    )
    run_id, saved_at = row["saved_run_id"], row["saved_at"]
    if not (
        is_gallery_id(gallery_id)
        and isinstance(relpath, str)
        and isinstance(size, int)
        and isinstance(mtime_ns, int)
        and (run_id is None or isinstance(run_id, int))
        and isinstance(saved_at, str)
    ):
        return None
    return LibraryItem(gallery_id, relpath, size, mtime_ns, run_id, saved_at)


def library_items(connection: Connection, ids: Iterable[int]) -> dict[int, LibraryItem]:
    """The index rows for ids, by gallery id; ids without a row, or with a malformed one, are
    left out. Whether the file is still there is library_file's question.
    """
    wanted = list(dict.fromkeys(ids))
    found: dict[int, LibraryItem] = {}
    for start in range(0, len(wanted), BATCH):
        chunk = wanted[start : start + BATCH]
        rows = connection.execute(
            select(AppLibraryItem.__table__).where(_COLUMNS.gallery_id.in_(chunk))
        )
        for row in rows.mappings():
            item = _item(dict(row))
            if item is not None:
                found[item.gallery_id] = item
    return found


def library_file(library: Path, item: LibraryItem, *, follow_symlinks: bool) -> Path | None:
    """item's cbz when it is still a regular file where a LIBRARY_SPLIT layout puts it, inside
    the library as the download code decides that; None when it is not.

    A link where the cbz should be, a path leading out of the library or a stored path of the
    wrong shape is None with a budgeted warning. Any other failure to look is raised.
    """
    if not _shape_ok(item.gallery_id, item.relpath):
        budgeted(log, REFUSED, "%s id=%d reason=not where a cbz goes", REFUSED, item.gallery_id)
        return None
    path = library.joinpath(*item.relpath.split("/"))
    try:
        check_contained(library, path.parent, follow_symlinks=follow_symlinks)
        return path if plain_stat(path) is not None else None
    except (LibraryError, FileExistsError) as error:
        budgeted(log, REFUSED, "%s id=%d reason=%s", REFUSED, item.gallery_id, error)
        return None
    except NotADirectoryError:
        return None


def _saved_at(mtime_ns: int) -> str:
    return as_text(datetime.fromtimestamp(mtime_ns / 1e9, UTC))


def _upsert(connection: Connection, found: list[_Found], run_id: int | None, saved: bool) -> None:
    """Insert or refresh rows. Only a save sets who saved it and when; a file found already
    there is dated by its own modification time.
    """
    statement = insert(AppLibraryItem)
    kept = ["relpath", "bytes", "mtime_ns", *(["saved_run_id", "saved_at"] if saved else [])]
    statement = statement.on_conflict_do_update(
        index_elements=[_COLUMNS.gallery_id],
        set_={name: statement.excluded[name] for name in kept},
    )
    now = utc_now()
    connection.execute(
        statement,
        [
            {
                "gallery_id": file.gallery_id,
                "relpath": file.relpath,
                "bytes": file.bytes,
                "mtime_ns": file.mtime_ns,
                "saved_run_id": run_id if saved else None,
                "saved_at": now if saved else _saved_at(file.mtime_ns),
            }
            for file in found
        ],
    )


def record_file(
    engine: Engine,
    library: Path,
    path: Path,
    gallery_id: int,
    run_id: int | None,
    *,
    saved: bool,
) -> None:
    """Index the cbz a download just saved or skipped. Never raises for the file system or
    the database: the gallery's outcome stands, and the failure is a warning.
    """
    try:
        stat = plain_stat(path)
        if stat is None:
            raise FileNotFoundError(errno.ENOENT, "the cbz is gone", str(path))
        relpath = path.relative_to(library).as_posix()
        with write(engine) as connection:
            _upsert(
                connection,
                [_Found(gallery_id, relpath, stat.st_size, stat.st_mtime_ns)],
                run_id,
                saved,
            )
    except FileExistsError:
        # A linked cbz is skipped, as Rust skipped it, but never served from the index.
        log.info("library row not written, the cbz is not a regular file id=%d", gallery_id)
    except (OSError, SQLAlchemyError) as error:
        log_failure(log, "library row not written", error, level=logging.WARNING, id=gallery_id)


def _preferred(gallery_id: int, relpath: str, split: int) -> bool:
    """True when relpath is in the folder LIBRARY_SPLIT puts gallery_id in now, the one a
    download looks in before it fetches anything.
    """
    folder = split_folder(Path("."), gallery_id, split).as_posix()
    return PurePosixPath(relpath).parent == PurePosixPath(folder)


def _file(
    entry: os.DirEntry[str], gallery_id: int, relpath: str, counts: Counter[str]
) -> Iterator[_Found]:
    if not entry.is_file(follow_symlinks=False):
        counts["skipped"] += 1
        return
    stat = entry.stat(follow_symlinks=False)
    yield _Found(gallery_id, relpath, stat.st_size, stat.st_mtime_ns)


def _walk(library: Path, follow_symlinks: bool, counts: Counter[str]) -> Iterator[_Found]:
    """Every regular `{id} *.cbz` where some LIBRARY_SPLIT layout puts it: in the library, in
    `{id}` or in a `{lo}~{hi}` holding its id. Folders follow the download code's link rule;
    a cbz that is a link, or a folder leading out of the library, is skipped.
    """
    with os.scandir(library) as top:
        for entry in top:
            gallery_id = _cbz_id(entry.name)
            if gallery_id is not None:
                yield from _file(entry, gallery_id, entry.name, counts)
                continue
            ids = _folder_ids(entry.name)
            if ids is None or not entry.is_dir():
                continue
            folder = library / entry.name
            try:
                check_contained(library, folder, follow_symlinks=follow_symlinks)
            except LibraryError as error:
                counts["skipped"] += 1
                budgeted(log, REFUSED, "%s folder=%s reason=%s", REFUSED, entry.name, error)
                continue
            with os.scandir(folder) as inside:
                for file in inside:
                    gallery_id = _cbz_id(file.name)
                    if gallery_id is not None and gallery_id in ids:
                        yield from _file(file, gallery_id, f"{entry.name}/{file.name}", counts)


def _index(engine: Engine, settings: Settings, batch: list[_Found], counts: Counter[str]) -> None:
    """Add or refresh the rows for one batch of found files. Of two files for one gallery,
    the one in the current LIBRARY_SPLIT folder is kept, else the one already indexed, else
    the first found; the others count as duplicates.
    """
    library, follow, split = (
        settings.library_path,
        settings.follow_folder_symlinks,
        settings.library_split,
    )
    with engine.connect() as connection:
        known = library_items(connection, (found.gallery_id for found in batch))

    def rank(found: _Found) -> tuple[bool, bool]:
        old = known.get(found.gallery_id)
        indexed = old is not None and old.relpath == found.relpath
        return _preferred(found.gallery_id, found.relpath, split), indexed

    chosen: dict[int, _Found] = {}
    for found in batch:
        counts["found"] += 1
        other = chosen.get(found.gallery_id)
        if other is not None:
            counts["duplicates"] += 1
            if rank(found) <= rank(other):
                continue
        chosen[found.gallery_id] = found
    seen = {found.relpath for found in batch}
    changes: list[_Found] = []
    for found in chosen.values():
        old = known.get(found.gallery_id)
        if old is not None and (old.relpath, old.bytes, old.mtime_ns) == (
            found.relpath,
            found.bytes,
            found.mtime_ns,
        ):
            counts["unchanged"] += 1
            continue
        if (
            old is not None
            and old.relpath not in seen
            and library_file(library, old, follow_symlinks=follow) is not None
        ):
            counts["duplicates"] += 1
            if rank(found)[0] <= _preferred(old.gallery_id, old.relpath, split):
                continue
        counts["added" if old is None else "updated"] += 1
        changes.append(found)
    if changes:
        with write(engine) as connection:
            _upsert(connection, changes, None, saved=False)


def _prune(engine: Engine, settings: Settings, counts: Counter[str]) -> None:
    """Delete the rows whose file is gone, a batch at a time in gallery id order. A row is
    deleted only if it still names the path found gone, so a download that indexed the
    gallery again meanwhile keeps its row.
    """
    library, follow = settings.library_path, settings.follow_folder_symlinks
    after = 0
    while True:
        with engine.connect() as connection:
            rows = (
                connection.execute(
                    select(AppLibraryItem.__table__)
                    .where(_COLUMNS.gallery_id > after)
                    .order_by(_COLUMNS.gallery_id)
                    .limit(BATCH)
                )
                .mappings()
                .all()
            )
        if not rows:
            return
        after = rows[-1]["gallery_id"]
        gone = []
        for row in rows:
            item = _item(dict(row))
            if item is None or library_file(library, item, follow_symlinks=follow) is None:
                gone.append({"id": row["gallery_id"], "path": row["relpath"]})
        if gone:
            with write(engine) as connection:
                removed = connection.execute(
                    delete(AppLibraryItem).where(
                        _COLUMNS.gallery_id == bindparam("id"),
                        _COLUMNS.relpath == bindparam("path"),
                    ),
                    gone,
                )
            counts["removed"] += removed.rowcount


SCAN_COUNTS = ("found", "added", "updated", "unchanged", "removed", "duplicates", "skipped")


def scan_library(engine: Engine, settings: Settings) -> Counter[str]:
    """Reconcile app_library_item with the cbz files in the library, without touching a file.

    Found files are added or refreshed first, then rows whose file is gone are deleted, so a
    library folder that cannot be read fails before any row is removed. Memory stays at one
    batch of rows; each batch is committed on its own, so a stopped scan keeps what it did.
    """
    counts: Counter[str] = Counter({name: 0 for name in SCAN_COUNTS})
    batch: list[_Found] = []
    for found in _walk(settings.library_path, settings.follow_folder_symlinks, counts):
        batch.append(found)
        if len(batch) == BATCH:
            _index(engine, settings, batch, counts)
            batch = []
    if batch:
        _index(engine, settings, batch, counts)
    _prune(engine, settings, counts)
    return counts
