# Standard library
import errno
import os
import stat
from pathlib import Path
from types import SimpleNamespace

# Third party
import pytest

# Internal
from app.core.files import (
    LinkLoopError,
    plain_stat,
    regular_or_absent,
    remove_regular,
    resolves_inside,
)


def in_the_way(tmp_path: Path, kind: str) -> Path:
    target = tmp_path / "target"
    target.write_bytes(b"keep me")
    path = tmp_path / "path"
    if kind == "directory":
        path.mkdir()
    elif kind == "symlink to a file":
        path.symlink_to(target)
    else:
        path.symlink_to(tmp_path / "gone")
    return path


def test_a_regular_file_is_true_and_nothing_there_is_false(tmp_path: Path) -> None:
    assert regular_or_absent(tmp_path / "absent") is False
    (tmp_path / "file").write_bytes(b"")
    assert regular_or_absent(tmp_path / "file") is True


@pytest.mark.parametrize("kind", ["directory", "symlink to a file", "dangling symlink"])
def test_anything_else_is_in_the_way_with_eexist_and_its_path(tmp_path: Path, kind: str) -> None:
    path = in_the_way(tmp_path, kind)
    with pytest.raises(FileExistsError, match="in the way and not a regular file") as caught:
        regular_or_absent(path)
    assert caught.value.errno == errno.EEXIST
    assert caught.value.filename == str(path)


def test_remove_regular_unlinks_a_regular_file_and_accepts_nothing_there(tmp_path: Path) -> None:
    (tmp_path / "file").write_bytes(b"x")
    remove_regular(tmp_path / "file")
    assert not (tmp_path / "file").exists()
    remove_regular(tmp_path / "file")


@pytest.mark.parametrize("kind", ["directory", "symlink to a file", "dangling symlink"])
def test_remove_regular_leaves_anything_else_and_refuses(tmp_path: Path, kind: str) -> None:
    path = in_the_way(tmp_path, kind)
    with pytest.raises(FileExistsError):
        remove_regular(path)
    assert path.is_dir() if kind == "directory" else path.is_symlink()
    assert (tmp_path / "target").read_bytes() == b"keep me"


def as_windows_shows(found: os.stat_result, tag: int) -> SimpleNamespace:
    return SimpleNamespace(
        st_mode=found.st_mode,
        st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT,
        st_reparse_tag=tag,
    )


# Windows' junction and symlink tags.
@pytest.mark.parametrize("tag", [0xA0000003, 0xA000000C])
def test_a_junction_or_link_is_in_the_way_as_windows_shows_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tag: int
) -> None:
    (tmp_path / "file").write_bytes(b"x")
    junction = as_windows_shows((tmp_path / "file").lstat(), tag)
    monkeypatch.setattr(Path, "lstat", lambda _self: junction)
    with pytest.raises(FileExistsError, match="in the way and not a regular file"):
        remove_regular(tmp_path / "file")
    assert (tmp_path / "file").exists()


# OneDrive's cloud placeholder and a CompactOS (WOF) file: reparse points that are plain files.
@pytest.mark.parametrize("tag", [0x9000001A, 0x80000017])
def test_a_cloud_or_compressed_file_is_a_plain_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tag: int
) -> None:
    (tmp_path / "file").write_bytes(b"x")
    placeholder = as_windows_shows((tmp_path / "file").lstat(), tag)
    monkeypatch.setattr(Path, "lstat", lambda _self: placeholder)
    assert plain_stat(tmp_path / "file") is placeholder


def test_plain_stat_returns_the_stat_of_the_kind_asked_for(tmp_path: Path) -> None:
    (tmp_path / "folder").mkdir()
    (tmp_path / "file").write_bytes(b"xy")
    assert plain_stat(tmp_path / "absent") is None
    found = plain_stat(tmp_path / "file")
    assert found is not None and found.st_size == 2
    assert plain_stat(tmp_path / "folder", stat.S_ISDIR) is not None
    with pytest.raises(FileExistsError, match="in the way and not a folder"):
        plain_stat(tmp_path / "file", stat.S_ISDIR)
    (tmp_path / "link").symlink_to(tmp_path / "folder")
    with pytest.raises(FileExistsError, match="in the way and not a folder"):
        plain_stat(tmp_path / "link", stat.S_ISDIR)


def test_resolves_inside_follows_links_both_ways(tmp_path: Path) -> None:
    folder = tmp_path / "folder"
    (folder / "sub").mkdir(parents=True)
    (tmp_path / "into").symlink_to(folder)
    (folder / "out").symlink_to(tmp_path)
    assert resolves_inside(folder / "sub" / "new", folder)
    assert resolves_inside(tmp_path / "into" / "new", folder)
    assert resolves_inside(folder / "sub" / ".." / "new", folder)
    assert not resolves_inside(folder / "out" / "new", folder)
    assert not resolves_inside(folder / ".." / "new", folder)
    assert not resolves_inside(tmp_path / "folder-beside", folder)


def test_resolves_inside_refuses_a_link_loop(tmp_path: Path) -> None:
    (tmp_path / "a").symlink_to(tmp_path / "b")
    (tmp_path / "b").symlink_to(tmp_path / "a")
    with pytest.raises(LinkLoopError, match="symlink loop"):
        resolves_inside(tmp_path / "a" / "x", tmp_path)
    with pytest.raises(LinkLoopError):
        resolves_inside(tmp_path / "x", tmp_path / "a")
