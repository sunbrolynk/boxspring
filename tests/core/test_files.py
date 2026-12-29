# Standard library
import errno
import stat
from pathlib import Path
from types import SimpleNamespace

# Third party
import pytest

# Internal
from app.core.files import plain_stat, regular_or_absent, remove_regular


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


def test_a_reparse_point_is_in_the_way_as_windows_shows_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "file").write_bytes(b"x")
    found = (tmp_path / "file").lstat()
    junction = SimpleNamespace(
        st_mode=found.st_mode, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT
    )
    monkeypatch.setattr(Path, "lstat", lambda _self: junction)
    with pytest.raises(FileExistsError, match="in the way and not a regular file"):
        remove_regular(tmp_path / "file")
    assert (tmp_path / "file").exists()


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
