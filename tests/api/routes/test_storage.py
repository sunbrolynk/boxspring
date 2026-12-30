# Standard library
import os
from pathlib import Path

# Third party
import pytest

# Internal
from tests.support import Server


def put(server: Server, data: bytes) -> None:
    path = server.settings.library_path / "300000 a.cbz"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    server.sql(
        "INSERT INTO app_library_item VALUES (300000, '300000 a.cbz', ?, 0, NULL, 't')", len(data)
    )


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
    assert (
        "storage not read root=logs error_type=FileNotFoundError error=No such file or directory"
        in caplog.text
    )
