# Standard library
import logging
import sys
from pathlib import Path
from typing import Any

# Third party
import pytest

# Internal
from app.services.logs import reader
from app.services.logs.names import LogNotFoundError
from app.services.logs.reader import (
    NoSuchLineError,
    last_problem,
    pointer,
    read_around,
    read_lines,
    split_pointer,
)
from tests.services.logs.test_reader import plain_lines, write


def numbers(lines: list[dict[str, Any]]) -> list[int]:
    return [line["n"] for line in lines]


def test_a_pointer_is_the_path_a_colon_and_the_line() -> None:
    assert pointer("runs/12.log", 340) == "runs/12.log:340"


@pytest.mark.parametrize(
    ("text", "split"),
    [
        ("runs/12.log:340", ("runs/12.log", 340)),
        ("server.log.1:1", ("server.log.1", 1)),
        ("server.log", ("server.log", None)),
        ("server.log:0", ("server.log:0", None)),
        ("server.log:", ("server.log:", None)),
        ("server.log:12a", ("server.log:12a", None)),
        ("server.log:\u0663", ("server.log:\u0663", None)),
        ("server.log:1\u0663", ("server.log:1\u0663", None)),
        (":5", (":5", None)),
    ],
)
def test_split_pointer_takes_only_a_positive_ascii_line_number(
    text: str, split: tuple[str, int | None]
) -> None:
    assert split_pointer(text) == split


def test_split_pointer_reads_back_what_pointer_writes() -> None:
    assert split_pointer(pointer("runs/7.log.1", 9)) == ("runs/7.log.1", 9)


def test_the_window_is_the_line_and_context_either_side_with_the_api_numbers(
    tmp_path: Path,
) -> None:
    write(tmp_path, "server.log", plain_lines(200))
    around = read_around(tmp_path, "server.log", 120, 3)
    assert numbers(around) == [117, 118, 119, 120, 121, 122, 123]
    tail = {line["n"]: line["text"] for line in read_lines(tmp_path, "server.log")["lines"]}
    assert [(line["n"], line["text"]) for line in around] == [(n, tail[n]) for n in range(117, 124)]
    assert around[3]["raw"] == b"[t] INFO    app.n: line 000000000000120"


def test_the_window_stops_at_the_first_and_the_last_line(tmp_path: Path) -> None:
    write(tmp_path, "server.log", plain_lines(10))
    assert numbers(read_around(tmp_path, "server.log", 2, 5)) == [1, 2, 3, 4, 5, 6, 7]
    assert numbers(read_around(tmp_path, "server.log", 9, 5)) == [4, 5, 6, 7, 8, 9, 10]
    assert numbers(read_around(tmp_path, "server.log", 10, 0)) == [10]


def test_a_line_past_the_end_or_not_finished_is_refused(tmp_path: Path) -> None:
    write(tmp_path, "server.log", plain_lines(3) + "[t] INFO    app.n: unfinished")
    assert numbers(read_around(tmp_path, "server.log", 3, 0)) == [3]
    for line in (4, 50):
        with pytest.raises(NoSuchLineError, match=f"server.log has no line {line}"):
            read_around(tmp_path, "server.log", line, 2)


def test_the_window_is_filtered_by_level_and_text_like_the_api(tmp_path: Path) -> None:
    write(
        tmp_path,
        "server.log",
        "[t] INFO    app.n: one\n"
        "[t] WARNING app.n: two Needle\n"
        "\tcontinued\n"
        "[t] ERROR   app.n: three\n",
    )
    assert numbers(read_around(tmp_path, "server.log", 2, 5, level="WARNING")) == [2, 3, 4]
    assert numbers(read_around(tmp_path, "server.log", 2, 5, q="needle")) == [2, 3]
    with pytest.raises(NoSuchLineError):
        read_around(tmp_path, "server.log", 9, 5, level="WARNING")


def test_a_window_starting_inside_a_record_keeps_the_numbers(tmp_path: Path) -> None:
    write(tmp_path, "server.log", "[t] ERROR   app.n: boom\n\ttrace one\n\ttrace two\n")
    around = read_around(tmp_path, "server.log", 3, 1)
    assert [(line["n"], line["text"], line["level"]) for line in around] == [
        (2, "\ttrace one", None),
        (3, "\ttrace two", None),
    ]


def test_a_window_needs_an_allowlisted_file(tmp_path: Path) -> None:
    write(tmp_path, "other.log", plain_lines(3))
    for path in ("other.log", "server.log"):
        with pytest.raises(LogNotFoundError):
            read_around(tmp_path, path, 1, 1)


RUN = [
    "[t] INFO    app.runs run=4: download run start",
    "[t] WARNING app.runs run=4: gallery not found",
    "[t] ERROR   app.runs run=4: gallery failed",
    "\tValueError: WARNING in a traceback",
    "[t] INFO    app.runs run=4: message with ] ERROR  in it",
    "[t] INFO    app.runs run=4: download run done",
]


def test_the_pointer_names_the_last_warning_or_error_of_the_run(tmp_path: Path) -> None:
    write(tmp_path, "runs/4.log", "\n".join(RUN) + "\n")
    assert last_problem(tmp_path, 4) == "runs/4.log:3"


@pytest.mark.parametrize("level", ["WARNING", "ERROR", "CRITICAL"])
def test_each_level_from_warning_up_is_pointed_at(tmp_path: Path, level: str) -> None:
    write(
        tmp_path,
        "runs/4.log",
        f"[t] INFO    app.x: a\n[t] {level:<7} app.x: b\n[t] INFO    app.x: c\n",
    )
    assert last_problem(tmp_path, 4) == "runs/4.log:2"


def test_a_run_with_only_info_and_debug_has_no_pointer(tmp_path: Path) -> None:
    write(tmp_path, "runs/4.log", "[t] DEBUG   app.x: a\n[t] INFO    app.x: WARNING b\n")
    assert last_problem(tmp_path, 4) is None
    assert last_problem(tmp_path, 5) is None


def test_the_current_file_wins_and_the_rotated_one_is_the_fallback(tmp_path: Path) -> None:
    write(tmp_path, "runs/4.log.1", "[t] ERROR   app.x: old\n[t] INFO    app.x: x\n")
    write(tmp_path, "runs/4.log", "[t] INFO    app.x: a\n")
    assert last_problem(tmp_path, 4) == "runs/4.log.1:1"
    write(tmp_path, "runs/4.log", "[t] INFO    app.x: a\n[t] WARNING app.x: new\n")
    assert last_problem(tmp_path, 4) == "runs/4.log:2"


def test_a_run_log_that_cannot_be_read_gives_no_pointer_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    write(tmp_path, "runs/4.log", "[t] ERROR   app.x: a\n")

    def refuse(*_args: object) -> None:
        raise PermissionError(13, "denied")

    monkeypatch.setattr(reader, "open_log", refuse)
    with caplog.at_level(logging.WARNING):
        assert last_problem(tmp_path, 4) is None
    assert "run log not read path=runs/4.log error_type=PermissionError" in caplog.text


def test_a_line_far_past_the_end_is_refused_not_an_error(tmp_path: Path) -> None:
    write(tmp_path, "server.log", plain_lines(3))
    for line, context in ((sys.maxsize, 5), (sys.maxsize - 2, 100_000)):
        with pytest.raises(NoSuchLineError):
            read_around(tmp_path, "server.log", line, context)
