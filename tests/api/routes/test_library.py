# Standard library
import io
import os
import struct
import zipfile
from pathlib import Path

# Third party
import pytest

# Internal
from app.services.library import cover
from tests.conftest import image_bytes
from tests.support import Server

ID = 300000
NAME = f"{ID} A title.cbz"
COVER = f"/api/galleries/{ID}/cover"


def cbz(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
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


def test_a_first_page_that_is_not_the_image_its_name_says_is_not_served(server: Server) -> None:
    put(server, cbz({f"{ID}-00001.jpg": b"<html><script>alert(1)</script></html>"}))
    assert_refused(server, "NO_COVER")


def test_a_first_page_over_the_page_limit_is_not_read(
    server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cover, "MAX_IMAGE_BYTES", 100)
    body = image_bytes("jpg")
    put(server, cbz({f"{ID}-00001.jpg": body + b"x" * (100 - len(body))}))
    assert server.http.get(COVER).status_code == 200
    put(server, cbz({f"{ID}-00001.jpg": body + b"x" * (101 - len(body))}), indexed=False)
    assert_refused(server, "NO_COVER")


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
    assert "cover not read id=300000 error_type=BadZipFile" in caplog.text


@pytest.mark.parametrize("gallery_id", ["0", "2147483648", "abc"])
def test_a_gallery_id_out_of_range_is_a_422(server: Server, gallery_id: str) -> None:
    assert server.http.get(f"/api/galleries/{gallery_id}/cover").status_code == 422


def test_the_cover_sends_no_request_anywhere(server: Server) -> None:
    put(server, cbz({f"{ID}-00001.jpg": image_bytes("jpg")}))
    assert server.http.get(COVER).status_code == 200
    server.sql("DELETE FROM app_library_item")
    assert_refused(server, "NOT_IN_LIBRARY")
    assert server.api.requests == [] and server.cdn.requests == []


def test_storage_lists_the_three_roots_and_the_indexed_library(server: Server) -> None:
    for folder in (server.settings.library_path, server.settings.log_path):
        folder.mkdir(parents=True, exist_ok=True)
    put(server, b"12345")
    server.sql("INSERT INTO app_library_item VALUES (500000, '500000 b.cbz', 7, 0, NULL, 't')")
    answer = server.http.get("/api/storage").json()
    assert answer["library"] == {"galleries": 2, "bytes": 12}
    roots = answer["roots"]
    assert [root["name"] for root in roots] == ["library", "database", "logs"]
    assert roots[0]["same_as"] is None
    assert [root["same_as"] for root in roots[1:]] == ["library", "library"]
    for root in roots:
        assert root["total"] >= root["free"] > 0 and root["used"] > 0
    assert str(server.root) not in server.http.get("/api/storage").text


def test_storage_on_two_disks_counts_each_once(
    server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = server.settings.library_path
    library.mkdir(parents=True, exist_ok=True)
    real_stat = os.stat

    def devices(path: object, *args: object, **kwargs: object) -> os.stat_result:
        found = real_stat(path, *args, **kwargs)  # type: ignore[arg-type]
        if Path(str(path)) != library:
            return found
        values = list(found)
        values[2] = found.st_dev + 1
        return os.stat_result(values)

    monkeypatch.setattr(os, "stat", devices)
    server.settings.log_path.mkdir(parents=True, exist_ok=True)
    roots = server.http.get("/api/storage").json()["roots"]
    assert [root["same_as"] for root in roots] == [None, None, "database"]


def test_a_root_that_cannot_be_read_is_null_with_a_warning(
    server: Server, caplog: pytest.LogCaptureFixture
) -> None:
    server.settings.library_path.mkdir(parents=True, exist_ok=True)
    missing = server.settings.log_path
    assert not missing.exists()
    answer = server.http.get("/api/storage").json()
    assert answer["roots"][2] == {
        "name": "logs",
        "total": None,
        "used": None,
        "free": None,
        "same_as": None,
    }
    assert answer["library"] == {"galleries": 0, "bytes": 0}
    assert "storage not read root=logs error_type=FileNotFoundError" in caplog.text
