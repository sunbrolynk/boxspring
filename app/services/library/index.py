"""The library index: app_library_item says which galleries have a cbz in the library and
where, written by downloads and reconciled by `library scan`. The file is the truth, so check a
row with library_file before using its path.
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
from sqlalchemy import Connection, Engine, bindparam, delete, func, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import SQLAlchemyError

# Internal
from app.core.config import Settings
from app.core.files import plain_stat
from app.core.logging import budgeted, log_failure
from app.db.app_models import AppLibraryItem, as_text, utc_now
from app.db.session import write
from app.services.library import LibraryError
from app.services.library.paths import (
    CBZ_NAME,
    check_contained,
    indexable_cbz_id,
    split_folder,
)
from app.services.nhentai.validation import MAX_DIGITS, is_gallery_id

log = logging.getLogger(__name__)

BATCH = 500
REFUSED = "library file refused"
EMPTY_FOLDER = "library folder empty"
MALFORMED = "library row malformed"
_COLUMNS = AppLibraryItem.__table__.c
_FOLDER = re.compile(rf"(0|[1-9][0-9]{{0,{MAX_DIGITS - 1}}})(?:~([1-9][0-9]{{0,{MAX_DIGITS}}}))?")


class ScanRefusedError(Exception):
    """The scan stopped before forgetting anything."""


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
    if indexable_cbz_id(name) != gallery_id or len(folders) > 1:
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
            if item is None:
                budgeted(log, MALFORMED, "%s id=%r, left out", MALFORMED, row["gallery_id"])
            else:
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
    """Index the cbz a download just saved or skipped. Never raises for the file system, the
    database or a file name: the gallery's outcome stands, and a failure is a warning.
    """
    try:
        relpath = path.relative_to(library).as_posix()
        if not _shape_ok(gallery_id, relpath):
            log.info(
                "library row not written, the cbz name is not one the library indexes id=%d",
                gallery_id,
            )
            return
        stat = plain_stat(path)
        if stat is None:
            raise FileNotFoundError(errno.ENOENT, "the cbz is gone", str(path))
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
    except (OSError, SQLAlchemyError, UnicodeError) as error:
        log_failure(log, "library row not written", error, level=logging.WARNING, id=gallery_id)


def _preferred(gallery_id: int, relpath: str, split: int) -> bool:
    """True when relpath is in the folder LIBRARY_SPLIT puts gallery_id in now, the one a
    download looks in before it fetches anything.
    """
    folder = split_folder(Path("."), gallery_id, split).as_posix()
    return PurePosixPath(relpath).parent == PurePosixPath(folder)


def _file(entry: os.DirEntry[str], relpath: str, counts: Counter[str]) -> _Found | None:
    """A file named like a cbz, as found; None when the index cannot take it (a link, not a
    regular file, a name the index refuses), counted as skipped with a warning, and None
    uncounted when it vanished meanwhile.
    """
    gallery_id = indexable_cbz_id(entry.name)
    if gallery_id is None or not entry.is_file(follow_symlinks=False):
        counts["skipped"] += 1
        budgeted(log, REFUSED, "%s name=%r reason=not an indexable cbz", REFUSED, relpath)
        return None
    try:
        stat = entry.stat(follow_symlinks=False)
    except FileNotFoundError:
        return None
    return _Found(gallery_id, relpath, stat.st_size, stat.st_mtime_ns)


def _folder(library: Path, entry: os.DirEntry[str]) -> list[os.DirEntry[str]]:
    """The entries of a split folder; ScanRefusedError when it cannot be read, or is a link
    leading nowhere, as an unmounted disk behind it would be, so its rows are never pruned.
    """
    # A Windows junction is not a symlink to Python, but leads elsewhere just the same.
    linked = entry.is_symlink() or entry.is_junction()
    try:
        with os.scandir(library / entry.name) as inside:
            return list(inside)
    except (FileNotFoundError, NotADirectoryError):
        if not linked:
            return []
        problem = "is a link leading nowhere"
    except OSError as error:
        problem = f"cannot be read: {error.strerror}"
    raise ScanRefusedError(
        f"the library folder {entry.name!r} {problem}; is its disk mounted? Nothing was forgotten"
    )


def _walk(
    library: Path, follow_symlinks: bool, counts: Counter[str], empty: list[str]
) -> Iterator[_Found]:
    """Every regular `{id} *.cbz` where some LIBRARY_SPLIT layout puts it: in the library, in
    `{id}` or in a `{lo}~{hi}` holding its id. A cbz that is a link, or a folder the download
    code would refuse, is skipped. The split folders with nothing in them go in empty.
    """
    with os.scandir(library) as top:
        for entry in top:
            if CBZ_NAME.fullmatch(entry.name):
                found = _file(entry, entry.name, counts)
                if found is not None:
                    yield found
                continue
            ids = _folder_ids(entry.name)
            if ids is None:
                continue
            try:
                check_contained(library, library / entry.name, follow_symlinks=follow_symlinks)
            except LibraryError as error:
                counts["skipped"] += 1
                budgeted(log, REFUSED, "%s folder=%r reason=%s", REFUSED, entry.name, error)
                continue
            entries = _folder(library, entry)
            if not entries:
                empty.append(entry.name)
            for file in entries:
                match = CBZ_NAME.fullmatch(file.name)
                if match is None or int(match[1]) not in ids:
                    continue
                found = _file(file, f"{entry.name}/{file.name}", counts)
                if found is not None:
                    yield found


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
    deleted only if it is still exactly the row found gone, so a download that indexed the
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
                gone.append(
                    {
                        "id": row["gallery_id"],
                        "path": row["relpath"],
                        "size": row["bytes"],
                        "mtime": row["mtime_ns"],
                    }
                )
        if gone:
            with write(engine) as connection:
                removed = connection.execute(
                    delete(AppLibraryItem).where(
                        _COLUMNS.gallery_id == bindparam("id"),
                        _COLUMNS.relpath == bindparam("path"),
                        _COLUMNS.bytes == bindparam("size"),
                        _COLUMNS.mtime_ns == bindparam("mtime"),
                    ),
                    gone,
                )
            counts["removed"] += removed.rowcount


SCAN_COUNTS = ("found", "added", "updated", "unchanged", "removed", "duplicates", "skipped")


def _indexed(engine: Engine) -> int:
    with engine.connect() as connection:
        return connection.execute(select(func.count()).select_from(AppLibraryItem)).scalar_one()


def _warn_empty(engine: Engine, folders: list[str]) -> None:
    """Warn for each empty split folder that indexed galleries are in; its rows are pruned."""
    with engine.connect() as connection:
        for folder in folders:
            prefix = f"{folder}/"
            indexed = connection.execute(
                select(func.count())
                .select_from(AppLibraryItem)
                .where(func.substr(_COLUMNS.relpath, 1, len(prefix)) == prefix)
            ).scalar_one()
            if indexed:
                budgeted(
                    log,
                    EMPTY_FOLDER,
                    "%s folder=%r indexed=%d; check that its disk is mounted, its galleries are "
                    "forgotten",
                    EMPTY_FOLDER,
                    folder,
                    indexed,
                )


def scan_library(
    engine: Engine, settings: Settings, counts: Counter[str] | None = None
) -> Counter[str]:
    """Reconcile app_library_item with the cbz files in the library, without touching a file.

    Found files are added or refreshed first, then rows whose file is gone are deleted. A
    library that cannot be read, a split folder that cannot be read or links nowhere, and a
    library with no cbz while rows exist all raise before any row is removed: an unmounted
    disk looks exactly like that. Memory stays at one batch of rows; each batch is committed
    on its own, so a stopped scan keeps what it did, and counts, when given, show it.
    """
    counts = Counter() if counts is None else counts
    counts.update({name: 0 for name in SCAN_COUNTS})
    batch: list[_Found] = []
    empty: list[str] = []
    for found in _walk(settings.library_path, settings.follow_folder_symlinks, counts, empty):
        batch.append(found)
        if len(batch) == BATCH:
            _index(engine, settings, batch, counts)
            batch = []
    if batch:
        _index(engine, settings, batch, counts)
    if counts["found"] == 0 and (indexed := _indexed(engine)):
        raise ScanRefusedError(
            f"found no galleries in the library but {indexed} are indexed; is the drive "
            "mounted? Nothing was forgotten"
        )
    _warn_empty(engine, empty)
    _prune(engine, settings, counts)
    return counts
