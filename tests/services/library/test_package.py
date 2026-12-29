# Standard library
import errno
import logging
import os
import stat
import time
import zipfile
from pathlib import Path
from zoneinfo import ZoneInfo

# Third party
import pytest

from app.core.logging import set_zone
from app.services.library import LibraryError, package

# Internal
from app.services.library.package import build_cbz, keep_or_clean
from app.services.library.pages import page_name
from tests.conftest import FIXTURES, image_bytes

COMICINFO = b'<?xml version="1.0" encoding="UTF-8"?><ComicInfo><Title>1 x</Title></ComicInfo>'
EXTS = ["jpg", "png", "webp", "gif"]


def write_pages(work: Path, gallery_id: int, exts: list[str]) -> list[str]:
    work.mkdir(parents=True, exist_ok=True)
    names = [page_name(gallery_id, n, ext) for n, ext in enumerate(exts, 1)]
    for name, ext in zip(names, exts, strict=True):
        (work / name).write_bytes(image_bytes(ext, name))
    return names


@pytest.fixture
def work(tmp_path: Path) -> Path:
    return tmp_path / "library" / "300000"


@pytest.fixture
def final(tmp_path: Path) -> Path:
    return tmp_path / "library" / "300000 Title.cbz"


def baseline_entries(gallery_id: int) -> list[list[str]]:
    """zipinfo columns of each entry the Rust cbz held: mode, version, os, ..., method, name."""
    text = (FIXTURES / "baseline" / f"list-{gallery_id}.txt").read_text(encoding="utf-8")
    return [line.split(maxsplit=9) for line in text.splitlines() if line.startswith("-")]


def test_pages_go_in_order_with_comicinfo_last_and_the_rust_entry_attributes(
    work: Path, final: Path
) -> None:
    names = write_pages(work, 300000, EXTS)
    build_cbz(300000, work, names, COMICINFO, final)
    with zipfile.ZipFile(final) as archive:
        assert archive.namelist() == [*names, "ComicInfo.xml"]
        assert archive.read("ComicInfo.xml") == COMICINFO
        for name, ext in zip(names, EXTS, strict=True):
            assert archive.read(name) == image_bytes(ext, name)
        for info in archive.infolist():
            assert info.compress_type == zipfile.ZIP_DEFLATED
            assert info.create_system == 3
            assert info.create_version == 20
            assert info.external_attr == 0o100666 << 16
            assert stat.filemode(info.external_attr >> 16) == "-rw-rw-rw-"
            assert info.extra == b""
            assert info.flag_bits & 0x08 == 0
        assert archive.testzip() is None


@pytest.mark.parametrize(
    ("gallery_id", "ext"), [(300000, "jpg"), (500000, "jpg"), (698330, "webp")]
)
def test_entry_names_order_and_attributes_match_the_rust_cbz(
    tmp_path: Path, gallery_id: int, ext: str
) -> None:
    rust = baseline_entries(gallery_id)
    page_count = len(rust) - 1
    work = tmp_path / str(gallery_id)
    names = write_pages(work, gallery_id, [ext] * page_count)
    final = tmp_path / f"{gallery_id} x.cbz"
    build_cbz(gallery_id, work, names, COMICINFO, final)
    with zipfile.ZipFile(final) as archive:
        ours = archive.infolist()
    assert [info.filename for info in ours] == [columns[-1] for columns in rust]
    for info, columns in zip(ours, rust, strict=True):
        mode, version, made_on, method = columns[0], columns[1], columns[2], columns[6]
        assert (mode, version, made_on, method) == ("-rw-rw-rw-", "2.0", "unx", "defN")
        assert stat.filemode(info.external_attr >> 16) == mode
        assert f"{info.create_version // 10}.{info.create_version % 10}" == version
        assert info.compress_type == zipfile.ZIP_DEFLATED


def test_a_finished_cbz_is_never_overwritten(work: Path, final: Path) -> None:
    names = write_pages(work, 300000, ["jpg"])
    final.write_bytes(b"the cbz a user already has")
    with pytest.raises(LibraryError, match="appeared while the gallery was built; left as it is"):
        build_cbz(300000, work, names, COMICINFO, final)
    assert final.read_bytes() == b"the cbz a user already has"
    assert sorted(p.name for p in work.iterdir()) == names


def test_the_temp_cbz_is_gone_after_a_move_by_hard_link(work: Path, final: Path) -> None:
    names = write_pages(work, 300000, ["jpg"])
    build_cbz(300000, work, names, COMICINFO, final)
    assert final.stat().st_nlink == 1
    assert sorted(p.name for p in work.iterdir()) == names


def link_unsupported(source: object, target: object) -> None:
    raise PermissionError(errno.EPERM, "Operation not permitted")


def test_without_hard_links_the_cbz_is_renamed_into_place(
    work: Path, final: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.services.library.package.os.link", link_unsupported)
    names = write_pages(work, 300000, ["jpg"])
    build_cbz(300000, work, names, COMICINFO, final)
    with zipfile.ZipFile(final) as archive:
        assert archive.namelist() == [*names, "ComicInfo.xml"]
    assert not (work / "300000.temp").exists()


def test_without_hard_links_a_cbz_that_appeared_meanwhile_is_left_alone(
    work: Path, final: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def appears_then_unsupported(source: object, target: object) -> None:
        final.write_bytes(b"written by another run")
        link_unsupported(source, target)

    monkeypatch.setattr("app.services.library.package.os.link", appears_then_unsupported)
    names = write_pages(work, 300000, ["jpg"])
    with pytest.raises(LibraryError, match="appeared while the gallery was built"):
        build_cbz(300000, work, names, COMICINFO, final)
    assert final.read_bytes() == b"written by another run"
    assert not (work / "300000.temp").exists()


def test_a_cross_device_link_fails_instead_of_copying(
    work: Path, final: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def cross_device(source: object, target: object) -> None:
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    def never(*args: object, **kwargs: object) -> None:
        raise AssertionError("a cross-device move must not fall back to a rename or a copy")

    monkeypatch.setattr("app.services.library.package.os.link", cross_device)
    monkeypatch.setattr("app.services.library.package.os.rename", never)
    monkeypatch.setattr("app.services.library.package.os.replace", never)
    for copy in ("copy", "copy2", "copyfile", "move"):
        monkeypatch.setattr(f"shutil.{copy}", never)
    names = write_pages(work, 300000, ["jpg"])
    with pytest.raises(OSError) as caught:
        build_cbz(300000, work, names, COMICINFO, final)
    assert caught.value.errno == errno.EXDEV
    assert not isinstance(caught.value, LibraryError)
    assert not final.exists()
    assert not (final.parent / "300000.temp").exists()
    assert not (work / "300000.temp").exists()
    assert sorted(p.name for p in work.iterdir()) == names


@pytest.mark.parametrize("kind", ["missing", "symlink", "directory"])
def test_a_page_that_is_not_a_regular_file_fails_and_removes_the_temp_cbz(
    work: Path, final: Path, kind: str
) -> None:
    names = write_pages(work, 300000, ["jpg", "jpg"])
    second = work / names[1]
    second.unlink()
    if kind == "symlink":
        second.symlink_to(work / names[0])
    elif kind == "directory":
        second.mkdir()
    if kind == "missing":
        with pytest.raises(LibraryError, match="vanished before it was archived"):
            build_cbz(300000, work, names, COMICINFO, final)
    else:
        with pytest.raises(FileExistsError, match="in the way and not a regular file") as caught:
            build_cbz(300000, work, names, COMICINFO, final)
        assert caught.value.errno == errno.EEXIST
        assert caught.value.filename == str(second)
    assert not final.exists()
    assert not (final.parent / "300000.temp").exists()
    assert not (work / "300000.temp").exists()
    assert (work / names[0]).exists()


def test_a_stale_temp_cbz_is_replaced_but_a_folder_in_its_place_is_refused(
    work: Path, final: Path
) -> None:
    names = write_pages(work, 300000, ["jpg"])
    (work / "300000.temp").write_bytes(b"half a zip from a crash")
    build_cbz(300000, work, names, COMICINFO, final)
    assert zipfile.is_zipfile(final)
    assert not (work / "300000.temp").exists()

    final.unlink()
    (work / "300000.temp").mkdir()
    with pytest.raises(FileExistsError, match="in the way and not a regular file") as caught:
        build_cbz(300000, work, names, COMICINFO, final)
    assert caught.value.errno == errno.EEXIST
    assert (work / "300000.temp").is_dir()
    assert not final.exists()


def fsynced_folders(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Spy on os.fsync and collect the inode of every directory it was given."""
    folders: list[int] = []
    real_fsync = os.fsync

    def spy(descriptor: int) -> None:
        info = os.fstat(descriptor)
        if stat.S_ISDIR(info.st_mode):
            folders.append(info.st_ino)
        real_fsync(descriptor)

    monkeypatch.setattr("app.services.library.package.os.fsync", spy)
    return folders


def test_the_destination_folder_is_fsynced_after_the_move(
    work: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folders = fsynced_folders(monkeypatch)
    names = write_pages(work, 300000, ["jpg"])
    split = tmp_path / "library" / "300000~300099"
    split.mkdir()
    build_cbz(300000, work, names, COMICINFO, split / "300000 x.cbz")
    assert folders == [split.stat().st_ino]


def test_no_folder_fsync_where_folders_cannot_be_opened(
    work: Path, final: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folders = fsynced_folders(monkeypatch)
    monkeypatch.setattr("app.services.library.package.os.name", "nt")
    names = write_pages(work, 300000, ["jpg"])
    build_cbz(300000, work, names, COMICINFO, final)
    assert folders == []
    assert zipfile.is_zipfile(final)


def test_cleanup_removes_exactly_the_pages_and_comicinfo_then_the_empty_folder(
    work: Path,
) -> None:
    names = write_pages(work, 300000, ["jpg", "png"])
    (work / "ComicInfo.xml").write_bytes(b"left by Rust")
    keep_or_clean(work, names, COMICINFO, cleanup=True)
    assert not work.exists()


def test_cleanup_keeps_anything_it_did_not_write_and_so_the_folder(
    work: Path, caplog: pytest.LogCaptureFixture
) -> None:
    names = write_pages(work, 300000, ["jpg"])
    (work / "300000 Title.cbz").write_bytes(b"split 1: the cbz lives here")
    (work / "notes.txt").write_bytes(b"mine")
    with caplog.at_level(logging.INFO):
        keep_or_clean(work, names, COMICINFO, cleanup=True)
    assert sorted(p.name for p in work.iterdir()) == ["300000 Title.cbz", "notes.txt"]
    assert f"work folder kept folder={work} reason=Directory not empty" in caplog.text


def test_cleanup_leaves_a_page_name_that_is_not_a_regular_file_and_warns(
    work: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    outside = tmp_path / "precious.jpg"
    outside.write_bytes(b"not ours")
    names = write_pages(work, 300000, ["jpg", "jpg"])
    (work / names[1]).unlink()
    (work / names[1]).symlink_to(outside)
    keep_or_clean(work, names, COMICINFO, cleanup=True)
    assert [p.name for p in work.iterdir()] == [names[1]]
    assert outside.read_bytes() == b"not ours"
    [record] = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert record.getMessage().startswith(
        f"temporary file not removed path={work / names[1]} error_type=FileExistsError error=[Errno 17] in the way and not a regular file"
    )


def test_without_cleanup_pages_stay_and_comicinfo_is_written_beside_them(work: Path) -> None:
    names = write_pages(work, 300000, ["jpg"])
    keep_or_clean(work, names, COMICINFO, cleanup=False)
    assert sorted(p.name for p in work.iterdir()) == sorted([*names, "ComicInfo.xml"])
    assert (work / "ComicInfo.xml").read_bytes() == COMICINFO


def test_without_cleanup_an_existing_comicinfo_is_never_overwritten(
    work: Path, caplog: pytest.LogCaptureFixture
) -> None:
    names = write_pages(work, 300000, ["jpg"])
    (work / "ComicInfo.xml").write_bytes(b"edited by hand")
    keep_or_clean(work, names, COMICINFO, cleanup=False)
    assert (work / "ComicInfo.xml").read_bytes() == b"edited by hand"
    assert (work / names[0]).exists()
    assert "ComicInfo.xml already in the work folder, left as it is" in caplog.text


@pytest.fixture
def linked_work(tmp_path: Path) -> tuple[Path, Path]:
    """A work folder that is a symlink to a folder outside it, same device: (link, real folder)."""
    real = tmp_path / "outside-folder"
    real.mkdir()
    (tmp_path / "library").mkdir()
    link = tmp_path / "library" / "300000"
    link.symlink_to(real)
    return link, real


def test_a_cbz_moved_into_a_symlinked_folder_never_overwrites(
    linked_work: tuple[Path, Path],
) -> None:
    link, real = linked_work
    names = write_pages(link, 300000, ["jpg"])
    (real / "300000 Title.cbz").write_bytes(b"the cbz a user already has")
    with pytest.raises(LibraryError, match="appeared while the gallery was built"):
        build_cbz(300000, link, names, COMICINFO, link / "300000 Title.cbz")
    assert (real / "300000 Title.cbz").read_bytes() == b"the cbz a user already has"
    assert not (real / "300000.temp").exists()
    (real / "300000 Title.cbz").unlink()
    build_cbz(300000, link, names, COMICINFO, link / "300000 Title.cbz")
    assert zipfile.is_zipfile(real / "300000 Title.cbz")


def test_inside_a_symlinked_folder_a_temp_cbz_that_is_a_link_is_refused(
    linked_work: tuple[Path, Path], tmp_path: Path
) -> None:
    link, real = linked_work
    names = write_pages(link, 300000, ["jpg"])
    (tmp_path / "precious").write_bytes(b"not ours")
    (real / "300000.temp").symlink_to(tmp_path / "precious")
    with pytest.raises(FileExistsError, match="in the way and not a regular file"):
        build_cbz(300000, link, names, COMICINFO, link / "300000 Title.cbz")
    assert (tmp_path / "precious").read_bytes() == b"not ours"
    assert (real / "300000.temp").is_symlink()


def test_inside_a_symlinked_folder_a_page_that_is_a_link_is_not_archived(
    linked_work: tuple[Path, Path], tmp_path: Path
) -> None:
    link, real = linked_work
    names = write_pages(link, 300000, ["jpg", "jpg"])
    (real / names[1]).unlink()
    (tmp_path / "precious.jpg").write_bytes(image_bytes("jpg"))
    (real / names[1]).symlink_to(tmp_path / "precious.jpg")
    with pytest.raises(FileExistsError, match="in the way and not a regular file"):
        build_cbz(300000, link, names, COMICINFO, link / "300000 Title.cbz")
    assert not (real / "300000 Title.cbz").exists()


def test_inside_a_symlinked_folder_comicinfo_is_never_written_through_a_link(
    linked_work: tuple[Path, Path], tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    link, real = linked_work
    names = write_pages(link, 300000, ["jpg"])
    (tmp_path / "precious.xml").write_bytes(b"not ours")
    (real / "ComicInfo.xml").symlink_to(tmp_path / "precious.xml")
    keep_or_clean(link, names, COMICINFO, cleanup=False)
    assert (tmp_path / "precious.xml").read_bytes() == b"not ours"
    assert "ComicInfo.xml already in the work folder, left as it is" in caplog.text

    (real / "ComicInfo.xml").unlink()
    (real / "ComicInfo.xml").symlink_to(tmp_path / "missing.xml")
    keep_or_clean(link, names, COMICINFO, cleanup=False)
    assert not (tmp_path / "missing.xml").exists()


def test_inside_a_symlinked_folder_cleanup_unlinks_nothing_through_a_link(
    linked_work: tuple[Path, Path], tmp_path: Path
) -> None:
    link, real = linked_work
    names = write_pages(link, 300000, ["jpg", "jpg"])
    (real / names[1]).unlink()
    (tmp_path / "precious.jpg").write_bytes(b"not ours")
    (real / names[1]).symlink_to(tmp_path / "precious.jpg")
    keep_or_clean(link, names, COMICINFO, cleanup=True)
    assert [p.name for p in real.iterdir()] == [names[1]]
    assert (real / names[1]).is_symlink()
    assert (tmp_path / "precious.jpg").read_bytes() == b"not ours"
    assert link.is_symlink()


def test_the_temp_cbz_is_built_beside_the_final_name_so_the_link_stays_in_one_folder(
    work: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    links: list[tuple[Path, Path]] = []
    real_link = os.link

    def spy(source: str | Path, target: str | Path) -> None:
        links.append((Path(source), Path(target)))
        real_link(source, target)

    monkeypatch.setattr("app.services.library.package.os.link", spy)
    names = write_pages(work, 300000, ["jpg"])
    split = tmp_path / "library" / "300000~300099"
    split.mkdir()
    build_cbz(300000, work, names, COMICINFO, split / "300000 x.cbz")
    assert links == [(split / "300000.temp", split / "300000 x.cbz")]
    assert not (split / "300000.temp").exists()
    assert sorted(p.name for p in work.iterdir()) == names


def test_a_stale_regular_temp_beside_the_final_name_is_replaced(work: Path, final: Path) -> None:
    names = write_pages(work, 300000, ["jpg"])
    (final.parent / "300000.temp").write_bytes(b"half a zip from a crash")
    build_cbz(300000, work, names, COMICINFO, final)
    assert zipfile.is_zipfile(final)
    assert not (final.parent / "300000.temp").exists()


@pytest.mark.parametrize("kind", ["directory", "symlink"])
def test_a_temp_beside_the_final_name_that_is_not_a_file_is_refused_and_left(
    work: Path, final: Path, tmp_path: Path, kind: str
) -> None:
    names = write_pages(work, 300000, ["jpg"])
    temp = final.parent / "300000.temp"
    (tmp_path / "precious").write_bytes(b"not ours")
    if kind == "directory":
        temp.mkdir()
    else:
        temp.symlink_to(tmp_path / "precious")
    with pytest.raises(FileExistsError, match="in the way and not a regular file"):
        build_cbz(300000, work, names, COMICINFO, final)
    assert temp.is_dir() if kind == "directory" else temp.is_symlink()
    assert (tmp_path / "precious").read_bytes() == b"not ours"
    assert not final.exists()
    assert (work / names[0]).exists()


def test_an_old_temp_left_in_the_work_folder_is_removed_and_cleanup_empties_it(
    work: Path, final: Path
) -> None:
    names = write_pages(work, 300000, ["jpg"])
    (work / "300000.temp").write_bytes(b"from an older version")
    build_cbz(300000, work, names, COMICINFO, final)
    assert not (work / "300000.temp").exists()
    keep_or_clean(work, names, COMICINFO, cleanup=True)
    assert not work.exists()
    assert zipfile.is_zipfile(final)


def test_cbz_entry_times_stay_in_the_process_zone_whatever_timezone_says(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process_local = time.struct_time((2026, 1, 15, 12, 0, 0, 3, 15, 0))
    monkeypatch.setattr(time, "localtime", lambda *_args: process_local)
    set_zone(ZoneInfo("Pacific/Kiritimati"))
    assert package._entry("x.jpg").date_time == (2026, 1, 15, 12, 0, 0)
