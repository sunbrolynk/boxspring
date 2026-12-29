# Standard library
import errno
from pathlib import Path

# Third party
import pytest

# Internal
from app.services.library import pages
from app.services.library.pages import header_ok, page_name
from tests.conftest import MAGIC, FakeCdn, FakeClock, ImagesFactory, image_bytes
from tests.services.library.pages.conftest import page_url, run, served


@pytest.mark.parametrize(
    ("ext", "good", "bad"),
    [
        ("jpg", [b"\xff\xd8\xff", MAGIC["jpg"]], [b"\xff\xd8", b"\xff\xd9\xff", MAGIC["png"]]),
        ("png", [MAGIC["png"]], [b"\x89PNG\r\n\x1a", b"\x89PNG\n\n\x1a\n", MAGIC["jpg"]]),
        ("gif", [b"GIF87a", b"GIF89a"], [b"GIF88a", b"gif89a", MAGIC["webp"]]),
        (
            "webp",
            [b"RIFF\x00\x00\x00\x00WEBP", MAGIC["webp"]],
            [b"RIFF\x00\x00\x00\x00WAVE", b"RIFF\x00\x00\x00WEBP", b"WEBP" * 3, b""],
        ),
    ],
)
def test_the_header_check_accepts_the_magic_bytes_of_its_own_type_only(
    ext: str, good: list[bytes], bad: list[bytes]
) -> None:
    check = header_ok(ext)
    assert all(check(head) for head in good)
    assert not any(check(head) for head in [*bad, b"<html>", b""])


@pytest.mark.parametrize("ext", ["jpeg", "JPG", "bmp", ""])
def test_an_unknown_extension_has_no_header_check(ext: str) -> None:
    with pytest.raises(ValueError, match="unknown image extension"):
        header_ok(ext)


def test_page_names_are_the_id_and_a_five_digit_page_number() -> None:
    assert page_name(300000, 1, "jpg") == "300000-00001.jpg"
    assert page_name(698330, 33, "webp") == "698330-00033.webp"
    assert page_name(5, 10000, "png") == "5-10000.png"


def test_a_good_leftover_page_is_reused_without_a_request(
    make_images: ImagesFactory, clock: FakeClock, tmp_path: Path
) -> None:
    leftover = image_bytes("jpg", "from an earlier run")
    (tmp_path / "300000-00001.jpg").write_bytes(leftover)
    cdn = FakeCdn()
    with make_images(cdn) as images:
        run(images, tmp_path, ["jpg", "jpg"], clock=clock)
    assert cdn.urls == [page_url("https://i.nhentai.net", 2)]
    assert (tmp_path / "300000-00001.jpg").read_bytes() == leftover


@pytest.mark.parametrize(
    "leftover",
    [b"", b"<html>502 Bad Gateway</html>", MAGIC["png"], image_bytes("jpg", "x" * 53)],
    ids=["empty", "html", "other-type", "whole-but-one-byte-over-the-cap"],
)
def test_a_bad_leftover_page_is_deleted_and_fetched_again(
    make_images: ImagesFactory,
    clock: FakeClock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    leftover: bytes,
) -> None:
    monkeypatch.setattr(pages, "MAX_IMAGE_BYTES", 64)
    (tmp_path / "300000-00001.jpg").write_bytes(leftover)
    cdn = FakeCdn()
    with make_images(cdn) as images:
        run(images, tmp_path, ["jpg"], clock=clock)
    assert cdn.urls == [page_url("https://i.nhentai.net", 1)]
    assert (tmp_path / "300000-00001.jpg").read_bytes() == served(1)
    assert f"leftover page is incomplete, fetching it again path={tmp_path}" in caplog.text
    assert f"size={len(leftover)}" in caplog.text


def test_a_whole_leftover_of_exactly_the_cap_is_kept(
    make_images: ImagesFactory, clock: FakeClock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pages, "MAX_IMAGE_BYTES", 64)
    leftover = image_bytes("jpg", "x" * 52)
    assert len(leftover) == 64
    (tmp_path / "300000-00001.jpg").write_bytes(leftover)
    cdn = FakeCdn()
    with make_images(cdn) as images:
        run(images, tmp_path, ["jpg"], clock=clock)
    assert cdn.urls == []
    assert (tmp_path / "300000-00001.jpg").read_bytes() == leftover


@pytest.mark.parametrize("kind", ["directory", "symlink"])
@pytest.mark.parametrize("linked", [False, True], ids=["plain-folder", "symlinked-folder"])
def test_a_leftover_that_is_not_a_regular_file_is_refused(
    make_images: ImagesFactory, clock: FakeClock, tmp_path: Path, kind: str, linked: bool
) -> None:
    outside = tmp_path / "outside.jpg"
    outside.write_bytes(image_bytes("jpg"))
    work = tmp_path / "work"
    if linked:
        (tmp_path / "outside-folder").mkdir()
        work.symlink_to(tmp_path / "outside-folder")
    else:
        work.mkdir()
    page = work / "300000-00001.jpg"
    if kind == "directory":
        page.mkdir()
    else:
        page.symlink_to(outside)
    cdn = FakeCdn()
    with make_images(cdn) as images:
        with pytest.raises(FileExistsError, match="in the way and not a regular file") as caught:
            run(images, work, ["jpg"], clock=clock)
    assert caught.value.errno == errno.EEXIST
    assert cdn.urls == []
    assert page.is_dir() if kind == "directory" else page.is_symlink()
    assert outside.read_bytes() == image_bytes("jpg")


def whole(ext: str) -> bytes:
    return image_bytes(ext, "from an earlier run")


def webp_size_off_by(delta: int) -> bytes:
    good = whole("webp")
    size = int.from_bytes(good[4:8], "little") + delta
    return good[:4] + size.to_bytes(4, "little") + good[8:]


@pytest.mark.parametrize(
    ("ext", "leftover"),
    [
        ("jpg", whole("jpg")[:-1]),
        ("jpg", whole("jpg") + b"\x00"),
        ("png", whole("png")[:-1]),
        ("png", whole("png")[:-4] + b"\x00\x00\x00\x00"),
        ("gif", whole("gif")[:-1]),
        ("webp", webp_size_off_by(1)),
        ("webp", webp_size_off_by(-1)),
        ("webp", whole("webp") + b"\x00"),
        ("jpg", MAGIC["jpg"][:4]),
        ("gif", b"GIF89a"),
    ],
    ids=[
        "jpg-cut-by-one",
        "jpg-trailing-byte",
        "png-iend-cut",
        "png-wrong-crc",
        "gif-no-trailer",
        "webp-size-one-over",
        "webp-size-one-under",
        "webp-trailing-byte",
        "jpg-shorter-than-12",
        "gif-shorter-than-12",
    ],
)
def test_a_leftover_page_that_does_not_end_as_its_format_must_is_fetched_again(
    make_images: ImagesFactory, clock: FakeClock, tmp_path: Path, ext: str, leftover: bytes
) -> None:
    assert header_ok(ext)(leftover[:12])
    (tmp_path / f"300000-00001.{ext}").write_bytes(leftover)
    cdn = FakeCdn()
    with make_images(cdn) as images:
        run(images, tmp_path, [ext], clock=clock)
    assert cdn.urls == [page_url("https://i.nhentai.net", 1, ext)]
    assert (tmp_path / f"300000-00001.{ext}").read_bytes() == served(1, ext)


@pytest.mark.parametrize("ext", ["jpg", "png", "gif", "webp"])
def test_a_leftover_page_that_ends_as_its_format_must_is_kept(
    make_images: ImagesFactory, clock: FakeClock, tmp_path: Path, ext: str
) -> None:
    (tmp_path / f"300000-00001.{ext}").write_bytes(whole(ext))
    cdn = FakeCdn()
    with make_images(cdn) as images:
        run(images, tmp_path, [ext], clock=clock)
    assert cdn.urls == []
    assert (tmp_path / f"300000-00001.{ext}").read_bytes() == whole(ext)
