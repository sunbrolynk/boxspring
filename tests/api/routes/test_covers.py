# Standard library
import errno
import io
import logging
import os
import struct
import tracemalloc
import zipfile
from pathlib import Path

# Third party
import pytest
from fastapi.testclient import TestClient

# Internal
from app.services.library import cover
from app.services.nhentai.gallery import IMAGE_LETTERS
from tests.conftest import FakeClock, image_bytes
from tests.support import Server, restored_logging, serve

ID = 300000
NAME = f"{ID} A title.cbz"
COVER = f"/api/galleries/{ID}/cover"


def cbz(members: dict[str, bytes], method: int = zipfile.ZIP_DEFLATED) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", method) as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def put(server: Server, data: bytes, relpath: str = NAME, *, indexed: bool = True) -> Path:
    path = server.settings.library_path / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if indexed:
        server.sql(
            "INSERT INTO app_library_item VALUES (?, ?, ?, 0, NULL, 't')",
            ID,
            relpath,
            len(data),
        )
    return path


@pytest.mark.parametrize(
    ("ext", "media_type"),
    [("jpg", "image/jpeg"), ("png", "image/png"), ("gif", "image/gif"), ("webp", "image/webp")],
)
def test_the_cover_is_the_first_page_with_the_type_its_name_says(
    server: Server, ext: str, media_type: str
) -> None:
    page = image_bytes(ext, "first")
    members = {f"{ID}-00002.{ext}": image_bytes(ext, "second"), f"{ID}-00001.{ext}": page}
    path = put(server, cbz({**members, "ComicInfo.xml": b"<x/>"}))
    response = server.http.get(COVER)
    assert response.status_code == 200
    assert response.content == page
    assert response.headers["content-type"] == media_type
    found = path.stat()
    assert response.headers["etag"] == f'"{found.st_size}-{found.st_mtime_ns}"'
    assert response.headers["cache-control"] == "private, max-age=86400"
    assert response.headers["x-content-type-options"] == "nosniff"


def test_a_stored_first_page_is_served(server: Server) -> None:
    put(server, cbz({f"{ID}-00001.jpg": image_bytes("jpg")}, zipfile.ZIP_STORED))
    response = server.http.get(COVER)
    assert response.status_code == 200
    assert response.content == image_bytes("jpg")


def test_a_cover_the_browser_has_is_a_304_without_a_body(server: Server) -> None:
    put(server, cbz({f"{ID}-00001.jpg": image_bytes("jpg")}))
    etag = server.http.get(COVER).headers["etag"]
    for header in (etag, f"W/{etag}", f'"other", {etag}', "*"):
        again = server.http.get(COVER, headers={"If-None-Match": header})
        assert again.status_code == 304, header
        assert again.content == b""
        assert again.headers["etag"] == etag
        assert again.headers["cache-control"] == "private, max-age=86400"
    assert server.http.get(COVER, headers={"If-None-Match": '"other"'}).status_code == 200


def test_a_changed_cbz_gets_a_new_etag(server: Server) -> None:
    path = put(server, cbz({f"{ID}-00001.jpg": image_bytes("jpg")}))
    etag = server.http.get(COVER).headers["etag"]
    os.utime(path, ns=(1, 1))
    changed = server.http.get(COVER, headers={"If-None-Match": etag})
    assert changed.status_code == 200
    assert changed.headers["etag"] == f'"{path.stat().st_size}-1"'


def assert_refused(server: Server, code: str) -> None:
    response = server.http.get(COVER)
    assert response.status_code == 404
    assert response.json()["code"] == code
    assert "etag" not in response.headers


def test_a_gallery_without_a_row_is_not_in_the_library_even_with_a_file(server: Server) -> None:
    put(server, cbz({f"{ID}-00001.jpg": image_bytes("jpg")}), indexed=False)
    assert_refused(server, "NOT_IN_LIBRARY")


def test_a_row_whose_file_is_gone_is_not_in_the_library(server: Server) -> None:
    put(server, cbz({f"{ID}-00001.jpg": image_bytes("jpg")})).unlink()
    assert_refused(server, "NOT_IN_LIBRARY")


def test_a_cbz_replaced_by_a_link_out_of_the_library_is_not_served(
    server: Server, tmp_path: Path
) -> None:
    path = put(server, b"")
    outside = tmp_path / "outside.cbz"
    outside.write_bytes(cbz({f"{ID}-00001.jpg": image_bytes("jpg", "secret")}))
    path.unlink()
    path.symlink_to(outside)
    assert_refused(server, "NOT_IN_LIBRARY")


def test_a_row_pointing_out_of_the_library_is_not_followed(server: Server, tmp_path: Path) -> None:
    (server.settings.library_path).mkdir(parents=True, exist_ok=True)
    (server.settings.library_path.parent / NAME).write_bytes(
        cbz({f"{ID}-00001.jpg": image_bytes("jpg")})
    )
    server.sql("INSERT INTO app_library_item VALUES (?, ?, 1, 0, NULL, 't')", ID, f"../{NAME}")
    assert_refused(server, "NOT_IN_LIBRARY")


def test_a_cbz_swapped_for_a_link_after_the_check_is_refused_on_open(
    server: Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = put(server, b"")
    outside = tmp_path / "outside.cbz"
    outside.write_bytes(cbz({f"{ID}-00001.jpg": image_bytes("jpg")}))
    real = cover.library_file

    def swapped(*args: object, **kwargs: object) -> Path | None:
        found = real(*args, **kwargs)  # type: ignore[arg-type]
        path.unlink()
        path.symlink_to(outside)
        return found

    monkeypatch.setattr(cover, "library_file", swapped)
    assert_refused(server, "NOT_IN_LIBRARY")


@pytest.mark.parametrize(
    "members",
    [
        {f"../{ID}-00001.jpg": image_bytes("jpg")},
        {f"/{ID}-00001.jpg": image_bytes("jpg")},
        {f"x/{ID}-00001.jpg": image_bytes("jpg")},
        {f"{ID}-00001.JPG": image_bytes("jpg")},
        {f"{ID}-00001.svg": b"<svg/>"},
        {f"{ID}-1.jpg": image_bytes("jpg")},
        {"500000-00001.jpg": image_bytes("jpg")},
        {"ComicInfo.xml": b"<x/>"},
    ],
    ids=["dot-dot", "absolute", "folder", "upper case", "svg", "unpadded", "other id", "none"],
)
def test_a_member_not_named_as_the_first_page_is_never_read(
    server: Server, members: dict[str, bytes]
) -> None:
    put(server, cbz(members))
    assert_refused(server, "NO_COVER")


def test_the_first_page_is_found_among_hostile_names(server: Server) -> None:
    page = image_bytes("png", "real")
    put(server, cbz({f"../{ID}-00001.jpg": image_bytes("jpg"), f"{ID}-00001.png": page}))
    response = server.http.get(COVER)
    assert response.content == page and response.headers["content-type"] == "image/png"


def test_a_first_page_that_is_not_the_image_its_name_says_is_not_served(
    server: Server, caplog: pytest.LogCaptureFixture
) -> None:
    put(server, cbz({f"{ID}-00001.jpg": b"<html><script>alert(1)</script></html>"}))
    assert_refused(server, "NO_COVER")
    assert "cover not read id=300000 reason=gallery 300000's first page is not a jpg" in (
        caplog.text
    )


def test_a_first_page_over_the_page_limit_is_not_read(
    server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cover, "MAX_IMAGE_BYTES", 100)
    body = image_bytes("jpg")
    put(server, cbz({f"{ID}-00001.jpg": body + b"x" * (100 - len(body))}))
    assert server.http.get(COVER).status_code == 200
    put(server, cbz({f"{ID}-00001.jpg": body + b"x" * (101 - len(body))}), indexed=False)
    assert_refused(server, "NO_COVER")


def bomb(expanded: int) -> bytes:
    """A first page of expanded zero bytes whose headers say it holds 100."""
    buffer = io.BytesIO()
    with (
        zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive,
        archive.open(f"{ID}-00001.jpg", "w") as member,
    ):
        for _ in range(expanded >> 20):
            member.write(bytes(1 << 20))
    data = bytearray(buffer.getvalue())
    for size in (data.find(b"PK\x03\x04") + 22, data.rfind(b"PK\x01\x02") + 24):
        struct.pack_into("<I", data, size, 100)
    return bytes(data)


def test_a_page_that_unpacks_past_its_declared_size_is_unpacked_no_further_than_the_limit(
    server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cover, "MAX_IMAGE_BYTES", 1 << 20)
    put(server, bomb(200 << 20))
    tracemalloc.start()
    try:
        assert_refused(server, "NO_COVER")
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 16 << 20


def test_a_member_holding_more_than_it_declares_is_not_served(server: Server) -> None:
    data = bytearray(cbz({f"{ID}-00001.jpg": image_bytes("jpg", "x" * 5000)}))
    central = data.rfind(b"PK\x01\x02")
    struct.pack_into("<I", data, central + 24, 10)
    put(server, bytes(data))
    assert_refused(server, "NO_COVER")


def test_a_cbz_that_is_not_a_zip_is_no_cover_and_a_warning(
    server: Server, caplog: pytest.LogCaptureFixture
) -> None:
    put(server, b"not a zip at all")
    assert_refused(server, "NO_COVER")
    assert (
        "cover not read id=300000 error_type=BadZipFile error=File is not a zip file" in caplog.text
    )


@pytest.mark.parametrize("gallery_id", ["0", "2147483648", "abc"])
def test_a_gallery_id_out_of_range_is_a_422(server: Server, gallery_id: str) -> None:
    assert server.http.get(f"/api/galleries/{gallery_id}/cover").status_code == 422


def test_the_cover_sends_no_request_anywhere(server: Server) -> None:
    put(server, cbz({f"{ID}-00001.jpg": image_bytes("jpg")}))
    assert server.http.get(COVER).status_code == 200
    server.sql("DELETE FROM app_library_item")
    assert_refused(server, "NOT_IN_LIBRARY")
    assert server.api.requests == [] and server.cdn.requests == []


def test_a_304_is_answered_without_reading_the_cbz(server: Server) -> None:
    path = put(server, cbz({f"{ID}-00001.jpg": image_bytes("jpg")}))
    etag = server.http.get(COVER).headers["etag"]
    found = path.stat()
    path.write_bytes(b"\0" * found.st_size)
    os.utime(path, ns=(found.st_atime_ns, found.st_mtime_ns))
    assert server.http.get(COVER, headers={"If-None-Match": etag}).status_code == 304


def test_a_split_folder_linked_out_is_not_served_when_links_are_not_followed(
    tmp_path: Path, clock: FakeClock
) -> None:
    outside = tmp_path / "other-disk"
    outside.mkdir()
    (outside / NAME).write_bytes(cbz({f"{ID}-00001.jpg": image_bytes("jpg")}))
    relpath = f"300000~300999/{NAME}"
    for follow, status in (("true", 200), ("false", 404)):
        root = tmp_path / follow
        with restored_logging(), serve(root, clock, FOLLOW_FOLDER_SYMLINKS=follow) as server:
            server.settings.library_path.mkdir(parents=True)
            (server.settings.library_path / "300000~300999").symlink_to(outside)
            server.sql("INSERT INTO app_library_item VALUES (?, ?, 1, 0, NULL, 't')", ID, relpath)
            response = server.http.get(COVER)
            assert response.status_code == status, follow
    assert response.json()["code"] == "NOT_IN_LIBRARY"


def test_the_cover_types_are_the_page_types_a_download_saves() -> None:
    assert set(cover.MEDIA_TYPES) == set(IMAGE_LETTERS)


def member_start(data: bytearray) -> int:
    name_length, extra_length = struct.unpack_from("<HH", data, 26)
    return 30 + name_length + extra_length


def broken(kind: str) -> bytes:
    """A cbz whose first page is not read, in one of the ways zipfile or the reader refuses."""
    page = image_bytes("jpg", "".join(chr(65 + n % 26) * (n % 7) for n in range(2000)))
    method = {"lzma": zipfile.ZIP_LZMA, "bzip2": zipfile.ZIP_BZIP2}.get(kind, zipfile.ZIP_DEFLATED)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", method) as archive:
        archive.writestr(f"{ID}-00001.jpg", page)
        if kind == "name":
            archive.writestr("\u00e9.jpg", b"x")
    data = bytearray(buffer.getvalue())
    central = data.rfind(b"PK\x01\x02")
    if kind == "deflate":
        # The first block header with the reserved block type 3.
        data[member_start(data)] = 0x07
    elif kind == "truncated":
        for offset in (18, central + 20):
            struct.pack_into("<I", data, offset, 10)
    elif kind == "unsupported":
        for offset in (8, central + 10):
            struct.pack_into("<H", data, offset, 99)
    elif kind == "name":
        # Flag bit 11 says UTF-8, but the name's bytes are not.
        data[:] = data.replace("\u00e9".encode(), b"\xff\xfe")
    elif kind == "encrypted":
        for offset in (6, central + 8):
            struct.pack_into("<H", data, offset, 1)
    elif kind == "moved":
        # The end record puts the central directory 1000 bytes on, so the page starts before byte 0.
        end = data.rfind(b"PK\x05\x06")
        struct.pack_into("<I", data, end + 16, central + 1000)
    elif kind in ("zip64", "at end"):
        data[:] = zip64_offset(data, central, 2**62 if kind == "zip64" else None)
    return bytes(data)


def zip64_offset(data: bytearray, central: int, offset: int | None) -> bytearray:
    """data with the page's offset moved into a zip64 extra field; None puts it at the end."""
    name_length = struct.unpack_from("<H", data, central + 28)[0]
    struct.pack_into("<I", data, central + 42, 0xFFFFFFFF)
    field = central + 46 + name_length
    data[field:field] = struct.pack("<HHQ", 1, 8, 0)
    struct.pack_into("<H", data, central + 30, 12)
    end = data.rfind(b"PK\x05\x06")
    struct.pack_into("<I", data, end + 12, struct.unpack_from("<I", data, end + 12)[0] + 12)
    struct.pack_into("<Q", data, field + 4, len(data) if offset is None else offset)
    return data


@pytest.mark.parametrize(
    ("kind", "logged"),
    [
        ("lzma", "reason=gallery 300000's first page uses an unknown compression"),
        ("deflate", "error_type=error "),
        ("truncated", "error_type=BadZipFile "),
        ("bzip2", "reason=gallery 300000's first page uses an unknown compression"),
        ("name", "error_type=UnicodeDecodeError "),
        ("unsupported", "reason=gallery 300000's first page uses an unknown compression"),
        ("encrypted", "error_type=RuntimeError "),
        ("moved", "reason=gallery 300000's first page lies outside the cbz"),
        ("zip64", "reason=gallery 300000's first page lies outside the cbz"),
        ("at end", "reason=gallery 300000's first page lies outside the cbz"),
    ],
)
def test_a_first_page_that_cannot_be_unpacked_is_no_cover_and_a_warning(
    server: Server, caplog: pytest.LogCaptureFixture, kind: str, logged: str
) -> None:
    put(server, broken(kind))
    assert_refused(server, "NO_COVER")
    assert f"cover not read id=300000 {logged}" in caplog.text


def test_a_cbz_cut_short_while_it_is_read_is_no_cover(
    server: Server, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    put(server, cbz({f"{ID}-00001.jpg": image_bytes("jpg")}))

    def cut_short(*_args: object) -> bytes:
        raise EOFError

    monkeypatch.setattr(zipfile.ZipExtFile, "read", cut_short)
    assert_refused(server, "NO_COVER")
    assert "cover not read id=300000 error_type=EOFError" in caplog.text


def failing(error: OSError) -> object:
    def read(*_args: object) -> bytes:
        raise error

    return read


class FailingDisk(io.BufferedReader):
    def read(self, *_args: object) -> bytes:
        raise OSError(errno.EIO, os.strerror(errno.EIO))


@pytest.mark.parametrize(
    "error",
    [OSError(errno.EINVAL, os.strerror(errno.EINVAL)), OSError("Invalid data stream")],
    ids=["seek", "decoder"],
)
def test_an_os_error_the_archive_caused_is_no_cover(
    server: Server,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error: OSError,
) -> None:
    put(server, cbz({f"{ID}-00001.jpg": image_bytes("jpg")}))
    monkeypatch.setattr(zipfile.ZipExtFile, "read", failing(error))
    assert_refused(server, "NO_COVER")
    assert "cover not read id=300000 error_type=OSError" in caplog.text


@pytest.mark.parametrize("where", ["opening", "reading"])
def test_a_disk_error_while_reading_a_cover_is_a_logged_500(
    server: Server, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, where: str
) -> None:
    put(server, cbz({f"{ID}-00001.jpg": image_bytes("jpg")}))
    if where == "opening":
        # zipfile answers this one with BadZipFile, the disk's error behind it.
        monkeypatch.setattr(
            os, "fdopen", lambda descriptor, _mode: FailingDisk(io.FileIO(descriptor, "rb"))
        )
    else:
        monkeypatch.setattr(
            zipfile.ZipExtFile, "read", failing(OSError(errno.EIO, os.strerror(errno.EIO)))
        )
    # Its own client, so the 500 is answered instead of raised into the test.
    http = TestClient(server.app, base_url="http://127.0.0.1", raise_server_exceptions=False)
    response = http.get(COVER, headers={"Authorization": f"Bearer {server.token}"})
    assert response.status_code == 500
    [line] = [r for r in caplog.records if "cover read failed" in r.getMessage()]
    assert line.levelno == logging.ERROR
    assert "id=300000 error_type=OSError" in line.getMessage()
    assert "cover not read" not in caplog.text
