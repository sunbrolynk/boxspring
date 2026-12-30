# Standard library
import logging
import os
import sqlite3
from collections import Counter
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

# Third party
import pytest
from sqlalchemy import Engine
from sqlalchemy.exc import OperationalError

# Internal
from app.core.config import Settings
from app.db.adopt import prepare_database
from app.services.library import index
from app.services.library.index import (
    LibraryItem,
    ScanRefusedError,
    library_file,
    library_items,
    record_file,
    scan_library,
)
from tests.conftest import rows
from tests.support import settings_for

ID = 300000
LAYOUTS = {0: f"{ID} t.cbz", 1: f"{ID}/{ID} t.cbz", 1000: f"300000~300999/{ID} t.cbz"}


class Library:
    def __init__(self, root: Path, engine: Engine, **values: str) -> None:
        self.root, self.engine = root, engine
        self.values = values
        self.path = root / "library"
        self.path.mkdir(exist_ok=True)

    @property
    def settings(self) -> Settings:
        return settings_for(self.root, **self.values)

    def put(self, relpath: str, data: bytes = b"cbz") -> Path:
        path = self.path / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def scan(self) -> dict[str, int]:
        return dict(scan_library(self.engine, self.settings))

    def rows(self) -> list[tuple[Any, ...]]:
        return rows(
            self.settings.database_path,
            "SELECT gallery_id, relpath, bytes, saved_run_id FROM app_library_item "
            "ORDER BY gallery_id",
        )

    def sql(self, statement: str, *args: object) -> None:
        with closing(sqlite3.connect(self.settings.database_path)) as conn, conn:
            conn.execute(statement, args)


@pytest.fixture
def library(tmp_path: Path) -> Iterator[Library]:
    engine = prepare_database(settings_for(tmp_path).database_path)
    yield Library(tmp_path, engine)
    engine.dispose()


def counts(**changed: int) -> dict[str, int]:
    return {name: changed.get(name, 0) for name in index.SCAN_COUNTS}


def tree(folder: Path) -> list[tuple[str, int, int]]:
    return sorted(
        (str(path.relative_to(folder)), path.lstat().st_size, path.lstat().st_mtime_ns)
        for path in folder.rglob("*")
    )


@pytest.mark.parametrize("split", LAYOUTS)
def test_a_scan_adds_a_cbz_in_each_split_layout_with_its_path_and_size(
    library: Library, split: int
) -> None:
    library.values["LIBRARY_SPLIT"] = str(split)
    library.put(LAYOUTS[split], b"12345")
    assert library.scan() == counts(found=1, added=1)
    assert library.rows() == [(ID, LAYOUTS[split], 5, None)]


def test_a_scan_finds_every_layout_whatever_the_split_is_now(library: Library) -> None:
    for relpath in ("1 a.cbz", "2/2 b.cbz", "0~999/3 c.cbz"):
        library.put(relpath)
    library.scan()
    assert [row[:2] for row in library.rows()] == [
        (1, "1 a.cbz"),
        (2, "2/2 b.cbz"),
        (3, "0~999/3 c.cbz"),
    ]


@pytest.mark.parametrize(
    "relpath",
    [
        "1000~1999/300000 t.cbz",
        "300001/300000 t.cbz",
        "notes/300000 t.cbz",
        "300000~300999/deeper/300000 t.cbz",
        "300000 t.zip",
        "300000t.cbz",
        "0300000 t.cbz",
    ],
)
def test_a_scan_leaves_out_a_cbz_no_layout_puts_there(library: Library, relpath: str) -> None:
    library.put(relpath)
    assert library.scan() == counts()
    assert library.rows() == []


@pytest.mark.parametrize(
    "name",
    ["300000 a:b.cbz", "300000 a\\b.cbz", os.fsdecode(b"300000 caf\xe9.cbz")],
    ids=["colon", "backslash", "not utf-8"],
)
@pytest.mark.parametrize("folder", ["", "300000~300999/"])
def test_a_cbz_whose_name_the_index_refuses_is_skipped_with_a_warning(
    library: Library, name: str, folder: str, caplog: pytest.LogCaptureFixture
) -> None:
    (library.path / folder).mkdir(exist_ok=True)
    (library.path / folder / name).write_bytes(b"x")
    assert library.scan() == counts(skipped=1)
    assert library.rows() == []
    assert f"library file refused name={folder + name!r}" in caplog.text


def test_plain_files_named_like_split_folders_are_passed_over(library: Library) -> None:
    library.put("300000")
    library.put("0~999")
    assert library.scan() == counts()


def test_a_rescan_counts_unchanged_files_and_refreshes_a_changed_one(library: Library) -> None:
    library.put(LAYOUTS[0], b"1")
    library.put("500000 other.cbz", b"2")
    library.scan()
    assert library.scan() == counts(found=2, unchanged=2)
    library.put(LAYOUTS[0], b"longer")
    assert library.scan() == counts(found=2, unchanged=1, updated=1)
    assert library.rows()[0] == (ID, LAYOUTS[0], 6, None)


def test_a_rescan_refreshes_a_file_whose_time_alone_changed(library: Library) -> None:
    path = library.put(LAYOUTS[0])
    library.scan()
    os.utime(path, ns=(1, 1))
    assert library.scan() == counts(found=1, updated=1)
    assert rows(library.settings.database_path, "SELECT mtime_ns FROM app_library_item") == [(1,)]


def test_a_scan_forgets_a_file_that_is_gone_and_follows_a_moved_one(library: Library) -> None:
    library.put(LAYOUTS[0])
    gone = library.put("500000 other.cbz")
    library.scan()
    gone.unlink()
    (library.path / LAYOUTS[0]).rename(library.path / f"{ID} new.cbz")
    assert library.scan() == counts(found=1, updated=1, removed=1)
    assert [row[:2] for row in library.rows()] == [(ID, f"{ID} new.cbz")]


def test_a_scan_never_touches_a_file(library: Library, tmp_path: Path) -> None:
    library.put(LAYOUTS[0])
    library.put("1/1 a.cbz")
    library.put("1/1-00001.jpg")
    (library.path / "2 link.cbz").symlink_to(tmp_path / "elsewhere.cbz")
    library.sql(
        "INSERT INTO app_library_item VALUES (9, '9 gone.cbz', 1, 1, NULL, 't')",
    )
    before = tree(library.path)
    library.scan()
    assert tree(library.path) == before


@pytest.mark.parametrize(
    "relpath", [f"../{ID} outside.cbz", f"{ID} a\x00b.cbz"], ids=["leads out", "nul"]
)
def test_a_crafted_row_is_removed_without_its_path_being_followed(
    library: Library, tmp_path: Path, relpath: str
) -> None:
    library.put("1 kept.cbz")
    library.scan()
    (tmp_path / f"{ID} outside.cbz").write_bytes(b"x")
    library.sql("INSERT INTO app_library_item VALUES (?, ?, 1, 1, NULL, 't')", ID, relpath)
    assert library.scan() == counts(found=1, unchanged=1, removed=1)
    assert (tmp_path / f"{ID} outside.cbz").exists()


def test_a_cbz_that_is_a_link_is_skipped_and_not_indexed(library: Library, tmp_path: Path) -> None:
    target = tmp_path / "real.cbz"
    target.write_bytes(b"x")
    (library.path / f"{ID} t.cbz").symlink_to(target)
    (library.path / "500000 inside.cbz").symlink_to(library.put("500000/500000 real.cbz"))
    assert library.scan() == counts(found=1, added=1, skipped=2)
    assert [row[:2] for row in library.rows()] == [(500000, "500000/500000 real.cbz")]


@pytest.mark.parametrize(("follow", "indexed"), [("true", True), ("false", False)])
def test_a_split_folder_linked_out_of_the_library_is_indexed_only_when_links_are_followed(
    library: Library, tmp_path: Path, follow: str, indexed: bool
) -> None:
    outside = tmp_path / "other-disk"
    outside.mkdir()
    (outside / f"{ID} t.cbz").write_bytes(b"x")
    (library.path / "300000~300999").symlink_to(outside)
    library.values["FOLLOW_FOLDER_SYMLINKS"] = follow
    expected = counts(found=1, added=1) if indexed else counts(skipped=1)
    assert library.scan() == expected
    assert len(library.rows()) == int(indexed)


def test_a_split_folder_linked_inside_the_library_is_indexed_without_following_links(
    library: Library,
) -> None:
    library.put(f"real/{ID} t.cbz")
    (library.path / "300000~300999").symlink_to(library.path / "real")
    library.values["FOLLOW_FOLDER_SYMLINKS"] = "false"
    assert library.scan() == counts(found=1, added=1)


def test_a_row_whose_folder_now_leads_out_is_forgotten_when_links_are_not_followed(
    library: Library, tmp_path: Path
) -> None:
    library.put(LAYOUTS[1000])
    library.put("1 kept.cbz")
    library.scan()
    real = library.path / "300000~300999"
    real.rename(tmp_path / "moved")
    real.symlink_to(tmp_path / "moved")
    library.values["FOLLOW_FOLDER_SYMLINKS"] = "false"
    assert library.scan() == counts(found=1, unchanged=1, skipped=1, removed=1)


def test_a_second_copy_in_the_current_split_folder_wins(library: Library) -> None:
    library.put(LAYOUTS[0])
    library.scan()
    library.put(LAYOUTS[1000])
    library.values["LIBRARY_SPLIT"] = "1000"
    assert library.scan() == counts(found=2, updated=1, duplicates=1)
    assert [row[1] for row in library.rows()] == [LAYOUTS[1000]]
    assert library.scan() == counts(found=2, unchanged=1, duplicates=1)


def test_a_second_copy_elsewhere_never_replaces_the_one_in_the_split_folder(
    library: Library,
) -> None:
    library.values["LIBRARY_SPLIT"] = "1000"
    library.put(LAYOUTS[1000])
    library.scan()
    library.put(LAYOUTS[0])
    assert library.scan() == counts(found=2, unchanged=1, duplicates=1)
    assert [row[1] for row in library.rows()] == [LAYOUTS[1000]]


def test_of_two_copies_outside_the_split_folder_the_indexed_one_stays(
    library: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    library.put(LAYOUTS[1])
    library.scan()
    library.put(LAYOUTS[0])
    library.values["LIBRARY_SPLIT"] = "1000"
    assert library.scan() == counts(found=2, unchanged=1, duplicates=1)
    assert [row[1] for row in library.rows()] == [LAYOUTS[1]]
    monkeypatch.setattr(index, "BATCH", 1)
    assert library.scan() == counts(found=2, unchanged=1, duplicates=1)
    assert [row[1] for row in library.rows()] == [LAYOUTS[1]]


def test_an_empty_library_with_indexed_rows_is_refused_and_nothing_is_forgotten(
    library: Library,
) -> None:
    library.put(LAYOUTS[0])
    library.scan()
    (library.path / LAYOUTS[0]).unlink()
    with pytest.raises(ScanRefusedError, match="found no galleries in the library but 1 are"):
        library.scan()
    assert len(library.rows()) == 1


def test_an_empty_library_with_no_rows_is_a_plain_empty_scan(library: Library) -> None:
    assert library.scan() == counts()


@pytest.mark.parametrize("follow", ["true", "false"])
def test_a_split_folder_linking_nowhere_is_refused_before_any_row_is_removed(
    library: Library, follow: str
) -> None:
    library.put("1 kept.cbz")
    library.put("2 gone.cbz")
    disk = library.put(f"disk/{ID} t.cbz").parent
    (library.path / "300000~300999").symlink_to(disk)
    library.scan()
    (library.path / "2 gone.cbz").unlink()
    (disk / f"{ID} t.cbz").unlink()
    disk.rmdir()
    library.values["FOLLOW_FOLDER_SYMLINKS"] = follow
    with pytest.raises(ScanRefusedError, match="'300000~300999' is a link leading nowhere"):
        library.scan()
    assert [row[0] for row in library.rows()] == [1, 2, ID]


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any folder")
def test_a_split_folder_that_cannot_be_read_is_refused(library: Library) -> None:
    library.put(LAYOUTS[1000])
    library.scan()
    folder = library.path / "300000~300999"
    folder.chmod(0)
    try:
        with pytest.raises(ScanRefusedError, match="'300000~300999' cannot be read"):
            library.scan()
    finally:
        folder.chmod(0o755)
    assert len(library.rows()) == 1


def test_a_work_folder_removed_while_the_scan_walks_is_nothing_there(library: Library) -> None:
    (library.path / "300000").mkdir()
    with os.scandir(library.path) as listing:
        [entry] = list(listing)
    (library.path / "300000").rmdir()
    assert index._folder(library.path, entry) == []


def test_a_cbz_removed_while_the_scan_walks_is_nothing_there(library: Library) -> None:
    library.put(LAYOUTS[0])
    with os.scandir(library.path) as listing:
        [entry] = list(listing)
    (library.path / LAYOUTS[0]).unlink()
    found: Counter[str] = Counter()
    assert index._file(entry, entry.name, found) is None
    assert found["skipped"] == 0


class Junction:
    """A directory entry as Windows shows a junction: not a symlink, but a junction."""

    name = "300000~300999"

    def is_symlink(self) -> bool:
        return False

    def is_junction(self) -> bool:
        return True


def test_a_split_folder_junction_leading_nowhere_is_refused(library: Library) -> None:
    with pytest.raises(ScanRefusedError, match="'300000~300999' is a link leading nowhere"):
        index._folder(library.path, Junction())  # type: ignore[arg-type]


def test_a_library_that_cannot_be_read_fails_before_any_row_is_removed(library: Library) -> None:
    library.put(LAYOUTS[0])
    library.scan()
    library.values["LIBRARY_PATH"] = str(library.root / "unmounted")
    with pytest.raises(FileNotFoundError):
        library.scan()
    assert len(library.rows()) == 1


def test_a_scan_works_in_batches_and_reaches_every_file(
    library: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(index, "BATCH", 2)
    for gallery_id in range(1, 6):
        library.put(f"{gallery_id} t.cbz")
    assert library.scan() == counts(found=5, added=5)
    for gallery_id in (1, 3, 5):
        (library.path / f"{gallery_id} t.cbz").unlink()
    assert library.scan() == counts(found=2, unchanged=2, removed=3)
    assert [row[0] for row in library.rows()] == [2, 4]


@pytest.mark.parametrize(
    ("column", "value"),
    [("relpath", f"{ID} saved meanwhile.cbz"), ("bytes", 99), ("mtime_ns", 99)],
)
def test_a_row_indexed_again_while_the_scan_looks_is_kept(
    library: Library, monkeypatch: pytest.MonkeyPatch, column: str, value: object
) -> None:
    library.put("1 kept.cbz")
    library.scan()
    library.sql("INSERT INTO app_library_item VALUES (?, ?, 1, 1, NULL, 't')", ID, LAYOUTS[0])
    real = index.library_file

    def downloaded_meanwhile(library_path: Path, item: LibraryItem, **kwargs: bool) -> None:
        if item.gallery_id != ID:
            return real(library_path, item, **kwargs)
        library.sql(f"UPDATE app_library_item SET {column} = ? WHERE gallery_id = ?", value, ID)
        return None

    monkeypatch.setattr(index, "library_file", downloaded_meanwhile)
    assert library.scan()["removed"] == 0
    assert len(library.rows()) == 2


def test_a_malformed_row_is_pruned(library: Library) -> None:
    library.put("1 kept.cbz")
    library.scan()
    library.sql("INSERT INTO app_library_item VALUES (?, ?, 'big', 1, NULL, 't')", ID, LAYOUTS[0])
    assert library.scan()["removed"] == 1
    assert [row[0] for row in library.rows()] == [1]


def item(relpath: str, gallery_id: int = ID) -> LibraryItem:
    return LibraryItem(gallery_id, relpath, 1, 1, None, "t")


@pytest.mark.parametrize("relpath", LAYOUTS.values())
def test_library_file_finds_a_cbz_where_a_layout_puts_it(library: Library, relpath: str) -> None:
    library.put(relpath)
    assert library_file(library.path, item(relpath), follow_symlinks=False) == (
        library.path / relpath
    )


@pytest.mark.parametrize(
    "relpath",
    [
        f"../{ID} t.cbz",
        f"300000~300999/../../{ID} t.cbz",
        f"1000~1999/{ID} t.cbz",
        f"300001/{ID} t.cbz",
        f"a/b/{ID} t.cbz",
        f"/{ID} t.cbz",
        f"{ID} a\\..\\b.cbz",
        "300001 t.cbz",
    ],
)
def test_library_file_refuses_a_stored_path_no_layout_makes_even_when_a_file_is_there(
    library: Library, tmp_path: Path, relpath: str, caplog: pytest.LogCaptureFixture
) -> None:
    target = Path(os.path.normpath(library.path / relpath.lstrip("/")))
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"x")
    assert library_file(library.path, item(relpath), follow_symlinks=True) is None
    assert "library file refused" in caplog.text


def test_library_file_is_none_for_a_nul_in_the_stored_path(library: Library) -> None:
    assert library_file(library.path, item(f"{ID} a\x00b.cbz"), follow_symlinks=True) is None


def test_library_file_is_none_when_its_folder_became_a_file(library: Library) -> None:
    library.put("300000")
    assert library_file(library.path, item(LAYOUTS[1]), follow_symlinks=True) is None


def test_library_file_is_none_for_a_file_gone_or_a_link(library: Library, tmp_path: Path) -> None:
    assert library_file(library.path, item(LAYOUTS[0]), follow_symlinks=True) is None
    (tmp_path / "real.cbz").write_bytes(b"x")
    (library.path / LAYOUTS[0]).symlink_to(tmp_path / "real.cbz")
    assert library_file(library.path, item(LAYOUTS[0]), follow_symlinks=True) is None


def test_library_items_gives_the_rows_asked_for_and_leaves_out_malformed_ones(
    library: Library, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(index, "BATCH", 2)
    library.sql("INSERT INTO app_library_item VALUES (1, '1 a.cbz', 3, 4, 7, 't')")
    library.sql("INSERT INTO app_library_item VALUES (2, x'35', 3, 4, NULL, 't')")
    library.sql("INSERT INTO app_library_item VALUES (3, '3 c.cbz', 'big', 4, NULL, 't')")
    library.sql("INSERT INTO app_library_item VALUES (4, '4 d.cbz', 3, 4, NULL, 't')")
    with library.engine.connect() as connection:
        found = library_items(connection, [2, 3, 4, 9, 1, 1])
    assert found == {
        1: LibraryItem(1, "1 a.cbz", 3, 4, 7, "t"),
        4: LibraryItem(4, "4 d.cbz", 3, 4, None, "t"),
    }
    left_out = [r for r in caplog.records if "library row malformed" in r.getMessage()]
    assert [r.getMessage() for r in left_out] == [
        "library row malformed id=2, left out",
        "library row malformed id=3, left out",
    ]
    assert all(r.levelno == logging.WARNING for r in left_out)


def test_an_empty_split_folder_with_indexed_galleries_is_pruned_with_a_warning(
    library: Library, caplog: pytest.LogCaptureFixture
) -> None:
    library.put("1 kept.cbz")
    library.put(LAYOUTS[1000])
    library.put("300000~300999/300001 other.cbz")
    library.scan()
    for name in (LAYOUTS[1000], "300000~300999/300001 other.cbz"):
        (library.path / name).unlink()
    assert library.scan() == counts(found=1, unchanged=1, removed=2)
    [line] = [r for r in caplog.records if "library folder empty" in r.getMessage()]
    assert line.levelno == logging.WARNING
    assert line.getMessage() == (
        "library folder empty folder='300000~300999' indexed=2; check that its disk is "
        "mounted, its galleries are forgotten"
    )


def test_an_empty_split_folder_without_indexed_galleries_is_not_warned_about(
    library: Library, caplog: pytest.LogCaptureFixture
) -> None:
    library.put("1 kept.cbz")
    (library.path / "300000~300999").mkdir()
    (library.path / "500000~500999").mkdir()
    library.put("500000~500999/500000 b.cbz")
    library.scan()
    assert "library folder empty" not in caplog.text


def test_a_save_records_its_run_and_time_and_a_skip_keeps_them(library: Library) -> None:
    path = library.put(LAYOUTS[0])
    os.utime(path, ns=(0, 86400 * 10**9))
    record_file(library.engine, library.path, path, ID, None, saved=False)
    stored = "SELECT relpath, saved_run_id, saved_at FROM app_library_item"
    assert rows(library.settings.database_path, stored) == [
        (LAYOUTS[0], None, "1970-01-02T00:00:00+00:00")
    ]
    record_file(library.engine, library.path, path, ID, 12, saved=True)
    [(_relpath, run_id, saved_at)] = rows(library.settings.database_path, stored)
    assert run_id == 12 and saved_at.startswith("20")
    path.write_bytes(b"grown")
    record_file(library.engine, library.path, path, ID, 13, saved=False)
    assert library.rows() == [(ID, LAYOUTS[0], 5, 12)]


def test_a_row_that_cannot_be_written_is_a_warning_and_never_raises(
    library: Library, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    path = library.put(LAYOUTS[0])

    def locked(_engine: Engine) -> Any:
        raise OperationalError("UPDATE", {}, sqlite3.OperationalError("database is locked"))

    monkeypatch.setattr(index, "write", locked)
    record_file(library.engine, library.path, path, ID, 1, saved=True)
    [record] = [r for r in caplog.records if "library row not written" in r.getMessage()]
    assert record.levelno == logging.WARNING
    assert "error_type=OperationalError" in record.getMessage()
    assert library.rows() == []


def test_a_cbz_gone_before_its_row_is_written_is_a_warning(
    library: Library, caplog: pytest.LogCaptureFixture
) -> None:
    record_file(library.engine, library.path, library.path / LAYOUTS[0], ID, 1, saved=True)
    assert "library row not written" in caplog.text
    assert "error_type=FileNotFoundError" in caplog.text
    assert library.rows() == []


def test_a_linked_cbz_is_not_indexed_and_not_warned_about(
    library: Library, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    (tmp_path / "real.cbz").write_bytes(b"x")
    (library.path / LAYOUTS[0]).symlink_to(tmp_path / "real.cbz")
    record_file(library.engine, library.path, library.path / LAYOUTS[0], ID, 1, saved=False)
    assert library.rows() == []
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert "the cbz is not a regular file" in caplog.text


@pytest.mark.parametrize(
    "name", ["300000 a:b.cbz", os.fsdecode(b"300000 caf\xe9.cbz")], ids=["colon", "not utf-8"]
)
def test_a_cbz_name_the_index_refuses_is_not_written_and_never_raises(
    library: Library, name: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    path = library.path / name
    path.write_bytes(b"x")
    record_file(library.engine, library.path, path, ID, 1, saved=False)
    assert library.rows() == []
    assert "the cbz name is not one the library indexes id=300000" in caplog.text
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
