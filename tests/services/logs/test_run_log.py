# Standard library
from pathlib import Path

# Third party
import pytest

# Internal
from app.services.logs.names import run_names
from app.services.logs.reader import read_run_log
from app.services.logs.retention import remove_run_log

# Written out, not imported: a changed cap must fail these tests.
CAP = 1024 * 1024


def write(log_dir: Path, run_id: int, rotated: bytes | None, current: bytes) -> None:
    folder = log_dir / "runs"
    folder.mkdir(parents=True, exist_ok=True)
    if rotated is not None:
        (folder / f"{run_id}.log.1").write_bytes(rotated)
    (folder / f"{run_id}.log").write_bytes(current)


def lines(prefix: bytes, size: int) -> bytes:
    """size bytes of distinct numbered lines, so a wrong offset shows in the content."""
    out = bytearray()
    n = 0
    while len(out) < size:
        out += prefix + b"%08d\n" % n
        n += 1
    return bytes(out[:size])


def test_a_log_over_the_cap_comes_back_in_cap_sized_reads(tmp_path: Path) -> None:
    current = lines(b"cur", CAP + CAP // 2)
    write(tmp_path, 1, None, current)
    first = read_run_log(tmp_path, 1, 0)
    assert first is not None
    data, offset = first
    assert (len(data), offset) == (CAP, CAP)
    assert data == current[:CAP]
    second = read_run_log(tmp_path, 1, offset)
    assert second == (current[CAP:], len(current))
    assert read_run_log(tmp_path, 1, len(current)) == (b"", len(current))


def test_one_read_crosses_from_the_rotated_file_into_the_current_one(tmp_path: Path) -> None:
    rotated, current = lines(b"old", 700 * 1024), lines(b"new", 700 * 1024)
    write(tmp_path, 2, rotated, current)
    first = read_run_log(tmp_path, 2, 0)
    assert first is not None
    data, offset = first
    assert (len(data), offset) == (CAP, CAP)
    assert data == rotated + current[: CAP - len(rotated)]
    second = read_run_log(tmp_path, 2, offset)
    assert second == (current[CAP - len(rotated) :], len(rotated) + len(current))


def test_a_log_under_the_cap_comes_back_whole(tmp_path: Path) -> None:
    write(tmp_path, 3, b"a\n", b"b\n")
    assert read_run_log(tmp_path, 3, 0) == (b"a\nb\n", 4)
    assert read_run_log(tmp_path, 3, 1) == (b"\nb\n", 4)


def test_no_file_is_none_and_the_files_are_named_by_the_id_only(tmp_path: Path) -> None:
    assert read_run_log(tmp_path, 4, 0) is None
    assert [name.path(tmp_path) for name in run_names(4)] == [
        tmp_path / "runs" / "4.log.1",
        tmp_path / "runs" / "4.log",
    ]
    write(tmp_path, 4, b"x", b"y")
    write(tmp_path, 5, None, b"z")
    remove_run_log(tmp_path, 4)
    assert sorted(p.name for p in (tmp_path / "runs").iterdir()) == ["5.log"]


@pytest.mark.parametrize("rotated", [None, b"r" * 10])
def test_the_api_returns_exactly_the_cap_and_its_offset(
    rotated: bytes | None, tmp_path: Path
) -> None:
    # The same reader serves GET /runs/{id}/log; see tests/api/routes/test_runs.py for the route.
    write(tmp_path, 6, rotated, lines(b"x", 2 * CAP))
    found = read_run_log(tmp_path, 6, 0)
    assert found is not None and len(found[0]) == CAP and found[1] == CAP
