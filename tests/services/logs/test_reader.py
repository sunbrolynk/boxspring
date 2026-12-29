# Standard library
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any, BinaryIO

# Third party
import pytest

# Internal
from app.services.logs import names, reader
from app.services.logs.names import LogName, LogNotFoundError, open_log
from app.services.logs.reader import download, read_lines, read_run_log

# Written out, not imported: a changed cap must fail these tests.
DEFAULT_TAIL = 256 * 1024
MAX_READ = 1024 * 1024
MAX_SCAN = 8 * 1024 * 1024
LINES = [
    "[2026-12-29T10:00:00-05:00] INFO    app.runs req=1a2b3c4d op=9f8e7d6c actor=user:3 run=12: "
    "download start",
    "[2026-12-29T10:00:01-05:00] ERROR   app.runs run=12: gallery failed",
    "\tTraceback (most recent call last):",
    "\tValueError: boom",
    "[2026-12-29T10:00:02-0500] WARNING app.old: old offset line",
    "[2026-12-29T10:00:03-05:00] DEBUG   app.x: Needle in a+b here",
    "[not a log line] at all",
]


@pytest.fixture(autouse=True)
def fresh_counts() -> Iterator[None]:
    reader._counted.clear()
    yield
    reader._counted.clear()


def write(log_dir: Path, relpath: str, text: str) -> Path:
    path = log_dir / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode())
    return path


def numbered(found: dict[str, Any]) -> list[tuple[int, str]]:
    return [(line["n"], line["text"]) for line in found["lines"]]


def plain_lines(count: int, start: int = 1, width: int = 40) -> str:
    """count distinct lines, each width bytes with its newline, numbered from start."""
    return "".join(
        f"[t] INFO    app.n: line {n:0{width - 25}d}\n" for n in range(start, start + count)
    )


def test_each_line_is_parsed_and_a_continuation_carries_the_line_it_continues(
    tmp_path: Path,
) -> None:
    write(tmp_path, "server.log", "\n".join(LINES) + "\n")
    found = read_lines(tmp_path, "server.log")
    first, error, trace, value, old, debug, odd = found["lines"]
    assert first == {
        "n": 1,
        "time": "2026-12-29T10:00:00-05:00",
        "level": "INFO",
        "logger": "app.runs",
        "context": {"req": "1a2b3c4d", "op": "9f8e7d6c", "actor": "user:3", "run": "12"},
        "text": "download start",
    }
    assert (error["n"], error["level"], error["text"]) == (2, "ERROR", "gallery failed")
    for n, line in ((3, trace), (4, value)):
        assert line["n"] == n
        assert {k: line[k] for k in ("time", "level", "logger", "context")} == {
            k: error[k] for k in ("time", "level", "logger", "context")
        }
    assert trace["text"] == "\tTraceback (most recent call last):"
    assert (old["time"], old["level"], old["logger"]) == (
        "2026-12-29T10:00:02-0500",
        "WARNING",
        "app.old",
    )
    assert (debug["n"], debug["context"]) == (6, {})
    assert odd == {
        "n": 7,
        "time": None,
        "level": None,
        "logger": None,
        "context": {},
        "text": "[not a log line] at all",
    }
    assert (found["start_line"], found["truncated"], found["reset"]) == (1, False, False)
    size = (tmp_path / "server.log").stat().st_size
    assert found["cursor"] == f"{(tmp_path / 'server.log').stat().st_ino}:{size}"
    assert found["scanned_bytes"] == size


def test_a_windows_line_end_is_not_part_of_the_text(tmp_path: Path) -> None:
    write(tmp_path, "server.log", "[t] INFO    app.x: one\r\n\ttwo\r\n")
    assert numbered(read_lines(tmp_path, "server.log")) == [(1, "one"), (2, "\ttwo")]


def test_a_record_separator_byte_does_not_split_a_line(tmp_path: Path) -> None:
    write(tmp_path, "server.log", "[t] INFO    app.x: a\x1cb\x1ec\n")
    assert numbered(read_lines(tmp_path, "server.log")) == [(1, "a\x1cb\x1ec")]


def test_numbers_are_the_same_from_the_tail_a_full_read_and_a_cursor(tmp_path: Path) -> None:
    path = write(tmp_path, "runs/4.log", plain_lines(100))
    whole = numbered(read_lines(tmp_path, "runs/4.log", tail_bytes=MAX_READ))
    assert [n for n, _text in whole] == list(range(1, 101))
    # 10 lines and half of the one before: the half line is left out.
    tail = read_lines(tmp_path, "runs/4.log", tail_bytes=10 * 40 + 20)
    assert numbered(tail) == whole[-10:]
    assert (tail["start_line"], tail["truncated"]) == (91, True)
    with path.open("a") as handle:
        handle.write(plain_lines(5, start=101))
    more = read_lines(tmp_path, "runs/4.log", after=tail["cursor"])
    assert numbered(more) == numbered(read_lines(tmp_path, "runs/4.log", tail_bytes=MAX_READ))[-5:]
    assert [n for n, _text in numbered(more)] == [101, 102, 103, 104, 105]
    assert more["start_line"] == 101 and more["reset"] is False


def test_a_tail_starting_exactly_on_a_line_keeps_that_line(tmp_path: Path) -> None:
    write(tmp_path, "server.log", plain_lines(10))
    tail = read_lines(tmp_path, "server.log", tail_bytes=3 * 40)
    assert [n for n, _text in numbered(tail)] == [8, 9, 10]
    shorter = read_lines(tmp_path, "server.log", tail_bytes=3 * 40 - 1)
    assert [n for n, _text in numbered(shorter)] == [9, 10]


def test_an_unfinished_last_line_waits_for_its_newline(tmp_path: Path) -> None:
    path = write(tmp_path, "server.log", "[t] INFO    app.x: one\n[t] INFO    app.x: tw")
    first = read_lines(tmp_path, "server.log")
    assert numbered(first) == [(1, "one")]
    assert first["cursor"].endswith(":23")
    with path.open("a") as handle:
        handle.write("o\n")
    assert numbered(read_lines(tmp_path, "server.log", after=first["cursor"])) == [(2, "two")]


def test_a_tail_inside_one_long_line_returns_nothing_and_a_cursor_past_it(
    tmp_path: Path,
) -> None:
    write(tmp_path, "server.log", "x" * 100 + "\n" + "y" * 100)
    found = read_lines(tmp_path, "server.log", tail_bytes=50)
    assert found["lines"] == [] and found["cursor"].endswith(":201")


def test_an_unchanged_file_polls_to_nothing_with_the_same_cursor(tmp_path: Path) -> None:
    write(tmp_path, "server.log", plain_lines(3))
    first = read_lines(tmp_path, "server.log")
    again = read_lines(tmp_path, "server.log", after=first["cursor"])
    assert (again["lines"], again["cursor"], again["reset"]) == ([], first["cursor"], False)
    assert again["start_line"] == 4


def test_a_shorter_file_resets_the_cursor_to_its_tail(tmp_path: Path) -> None:
    path = write(tmp_path, "server.log", plain_lines(20))
    first = read_lines(tmp_path, "server.log")
    with path.open("r+b") as handle:
        handle.truncate(0)
        handle.write(plain_lines(2, start=500).encode())
    after = read_lines(tmp_path, "server.log", after=first["cursor"])
    assert after["reset"] is True
    assert [n for n, _text in numbered(after)] == [1, 2]
    assert after["lines"][0]["text"] == f"line {500:015d}"


def test_a_rotated_file_resets_the_cursor_to_the_new_files_tail(tmp_path: Path) -> None:
    path = write(tmp_path, "server.log", plain_lines(2))
    first = read_lines(tmp_path, "server.log")
    path.rename(tmp_path / "server.log.1")
    write(tmp_path, "server.log", plain_lines(50, start=3))
    after = read_lines(tmp_path, "server.log", after=first["cursor"])
    assert after["reset"] is True
    assert [n for n, _text in numbered(after)] == list(range(1, 51))
    assert after["cursor"] == f"{path.stat().st_ino}:{50 * 40}"


def test_a_poll_reads_at_most_1_mib_and_says_more_is_waiting(tmp_path: Path) -> None:
    path = write(tmp_path, "server.log", "")
    start = read_lines(tmp_path, "server.log")
    count = (MAX_READ + MAX_READ // 2) // 40
    with path.open("a") as handle:
        handle.write(plain_lines(count))
    first = read_lines(tmp_path, "server.log", after=start["cursor"])
    assert first["scanned_bytes"] == MAX_READ and first["truncated"] is True
    assert len(first["lines"]) == MAX_READ // 40
    rest = read_lines(tmp_path, "server.log", after=first["cursor"])
    assert rest["truncated"] is False
    assert len(first["lines"]) + len(rest["lines"]) == count
    assert rest["lines"][0]["n"] == first["lines"][-1]["n"] + 1


def test_the_default_tail_is_256_kib(tmp_path: Path) -> None:
    write(tmp_path, "server.log", plain_lines(300 * 1024 // 40))
    found = read_lines(tmp_path, "server.log")
    assert found["scanned_bytes"] == DEFAULT_TAIL and found["truncated"] is True
    assert reader.DEFAULT_TAIL_BYTES == DEFAULT_TAIL


def test_a_level_keeps_records_at_or_above_it_with_their_continuations(tmp_path: Path) -> None:
    write(tmp_path, "server.log", "\n".join(LINES) + "\n")
    warnings = read_lines(tmp_path, "server.log", level="WARNING")
    assert [line["n"] for line in warnings["lines"]] == [2, 3, 4, 5]
    debug = read_lines(tmp_path, "server.log", level="DEBUG")
    assert [line["n"] for line in debug["lines"]] == [1, 2, 3, 4, 5, 6]
    errors = read_lines(tmp_path, "server.log", level="ERROR")
    assert [line["n"] for line in errors["lines"]] == [2, 3, 4]


def test_q_is_a_plain_substring_ignoring_case_and_keeps_the_whole_record(
    tmp_path: Path,
) -> None:
    write(tmp_path, "server.log", "\n".join(LINES) + "\n")
    assert [line["n"] for line in read_lines(tmp_path, "server.log", q="NEEDLE")["lines"]] == [6]
    assert [line["n"] for line in read_lines(tmp_path, "server.log", q="a+b")["lines"]] == [6]
    assert read_lines(tmp_path, "server.log", q="a.b")["lines"] == []
    assert [line["n"] for line in read_lines(tmp_path, "server.log", q="valueerror")["lines"]] == [
        2,
        3,
        4,
    ]
    both = read_lines(tmp_path, "server.log", level="ERROR", q="needle")
    assert both["lines"] == []


def test_a_filtered_read_scans_at_most_8_mib(tmp_path: Path) -> None:
    early = "[t] INFO    app.x: early needle\n"
    filler = plain_lines(MAX_SCAN // 40)
    write(tmp_path, "server.log", early + filler)
    found = read_lines(tmp_path, "server.log", q="needle")
    assert found["lines"] == [] and found["truncated"] is True
    assert found["scanned_bytes"] == MAX_SCAN
    write(tmp_path, "runs/1.log", early + plain_lines(MAX_SCAN // 40 - 1))
    whole = read_lines(tmp_path, "runs/1.log", q="needle")
    assert [line["n"] for line in whole["lines"]] == [1]
    assert whole["truncated"] is False


def test_filtered_matches_are_cut_to_tail_bytes_keeping_the_newest(tmp_path: Path) -> None:
    write(tmp_path, "server.log", plain_lines(100))
    found = read_lines(tmp_path, "server.log", q="line", tail_bytes=5 * 40)
    assert [line["n"] for line in found["lines"]] == [96, 97, 98, 99, 100]
    assert found["truncated"] is True
    exact = read_lines(tmp_path, "server.log", q="line", tail_bytes=100 * 40)
    assert len(exact["lines"]) == 100 and exact["truncated"] is False


def test_a_poll_at_a_cursor_it_gave_takes_the_line_count_from_memory(tmp_path: Path) -> None:
    path = write(tmp_path, "server.log", plain_lines(10))
    first = read_lines(tmp_path, "server.log")
    data = path.read_bytes()
    # Same size, same inode, two fewer newlines: only a recount would see the change.
    path.write_bytes(data[:40].replace(b"\n", b" ") + data[40:80].replace(b"\n", b" ") + data[80:])
    again = read_lines(tmp_path, "server.log", after=first["cursor"])
    assert again["start_line"] == 11
    assert read_lines(tmp_path, "server.log")["start_line"] == 1
    assert read_lines(tmp_path, "server.log", tail_bytes=40)["start_line"] == 8


def test_the_remembered_counts_stay_bounded() -> None:
    for offset in range(300):
        reader._remember(("server.log", 1, 1), offset, offset)
    assert len(reader._counted) <= 256
    assert reader._counted[("server.log", 1, 1, 299)] == 299


def test_an_unknown_or_linked_name_reads_nothing(tmp_path: Path) -> None:
    write(tmp_path, "2025-01-01.log", "rust\n")
    (tmp_path / "server.log").symlink_to(tmp_path / "2025-01-01.log")
    for path in ("2025-01-01.log", "server.log", "../server.log", "security.log"):
        with pytest.raises(LogNotFoundError):
            read_lines(tmp_path, path)
        with pytest.raises(LogNotFoundError):
            download(tmp_path, path)


def test_a_download_is_the_files_bytes_as_opened_and_closes_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = os.urandom(MAX_READ + 10)
    path = write(tmp_path, "runs/3.log.1", "")
    path.write_bytes(body)
    opened: list[BinaryIO] = []

    def kept(log_dir: Path, name: LogName) -> BinaryIO:
        opened.append(open_log(log_dir, name))
        return opened[-1]

    monkeypatch.setattr(reader, "open_log", kept)
    name, pieces = download(tmp_path, "runs/3.log.1")
    with path.open("ab") as handle:
        handle.write(b"written after the open\n")
    assert name == "runs-3.log.1"
    chunks = list(pieces)
    assert b"".join(chunks) == body and len(chunks) == 2
    assert opened[0].closed


def test_a_run_log_that_is_a_link_is_no_log_for_the_old_route(tmp_path: Path) -> None:
    write(tmp_path, "elsewhere.txt", "outside\n")
    (tmp_path / "runs").mkdir()
    (tmp_path / "runs" / "8.log").symlink_to(tmp_path / "elsewhere.txt")
    assert read_run_log(tmp_path, 8, 0) is None
    write(tmp_path, "runs/8.log.1", "rotated\n")
    assert read_run_log(tmp_path, 8, 0) == (b"rotated\n", 8)


def test_a_half_that_cannot_be_opened_fails_the_read_instead_of_vanishing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(tmp_path, "runs/1.log.1", "old\n")
    write(tmp_path, "runs/1.log", "new\n")
    real = os.open

    def refused(path: Path, flags: int) -> int:
        if str(path).endswith(".log.1"):
            raise PermissionError(13, "Permission denied")
        return real(path, flags)

    monkeypatch.setattr(names.os, "open", refused)
    with pytest.raises(PermissionError):
        read_run_log(tmp_path, 1, 0)
    with pytest.raises(PermissionError):
        read_lines(tmp_path, "runs/1.log.1")
    assert numbered(read_lines(tmp_path, "runs/1.log")) == [(1, "new")]
