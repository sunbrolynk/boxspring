# Standard library
import logging
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

# Third party
import pytest

# Internal
from app.core.logging import (
    LINE_PATTERN,
    Op,
    configure_logging,
    current_actor,
    current_op,
    current_request,
    current_run,
    run_logging,
    set_redacted_values,
    set_zone,
    utc_offset,
)
from app.core.logging.format import LineFormatter
from tests.core.logging.conftest import lines

# The reader's contract, written out so a change to the code's pattern shows up here.
CONTRACT = re.compile(r"^\[([^\]]+)\] (DEBUG|INFO|WARNING|ERROR|CRITICAL) +(\S+)((?: \w+=\S+)*): ")
STAMP = re.compile(r"^\[\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d\] ")
FORGED = "[2026-01-01T00:00:00+00:00] INFO    app.x: forged"
JANUARY = datetime(2026, 1, 15, 12, tzinfo=UTC).timestamp()
JULY = datetime(2026, 7, 15, 12, tzinfo=UTC).timestamp()

SENTINEL_CONFIGURED = "SENTINELconfigured0"
SENTINEL_CREDENTIALS = ("bxs_SENTINELbxs0000", "nha_SENTINELnha0000")
SENTINEL_VALUES = (
    "SENTINELpw00",
    "SENTINELTOTP00",
    "SENTINELcookie00",
    "SENTINELprefs00",
    "SENTINELauthkey0",
    "SENTINELbearer0",
    "SENTINELuser",
    "SENTINELpass",
)
SENTINEL_TEXT = (
    f"api={SENTINEL_CONFIGURED} new={SENTINEL_CREDENTIALS[0]} old={SENTINEL_CREDENTIALS[1]} "
    "password=SENTINELpw00 totp=SENTINELTOTP00 "
    "Cookie: boxspring_session=SENTINELcookie00; prefs=SENTINELprefs00 "
    "Authorization: Key SENTINELauthkey0 header Bearer SENTINELbearer0 "
    "url=https://SENTINELuser:SENTINELpass@example.org/x"
)
HIDDEN = (SENTINEL_CONFIGURED, *SENTINEL_CREDENTIALS, *SENTINEL_VALUES)


def formatted(message: str, created: float = JANUARY, **extra: object) -> str:
    record = logging.makeLogRecord(
        {"name": "app.t", "levelno": logging.INFO, "levelname": "INFO", "msg": message, **extra}
    )
    record.created = created
    return LineFormatter().format(record)


def every_handler(tmp_path: Path, capsys: pytest.CaptureFixture[str], log: object) -> list[str]:
    """What stderr, server.log, security.log and a run's file hold after log() ran."""
    folder = tmp_path / "log"
    configure_logging(False, folder)
    with run_logging(7, folder):
        assert callable(log)
        log()
    files = [folder / "server.log", folder / "security.log", folder / "runs" / "7.log"]
    outputs = [capsys.readouterr().err, *(path.read_text(encoding="utf-8") for path in files)]
    assert all(outputs), "a handler wrote nothing"
    return outputs


def test_every_handler_writes_lines_the_reader_parses(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def log() -> None:
        logging.getLogger("app.auth").warning("sign-in refused reason=%s", "wrong password")

    for output in every_handler(tmp_path, capsys, log):
        [line] = output.splitlines()
        match = CONTRACT.match(line)
        assert match is not None, line
        assert match.group(2, 3, 4) == ("WARNING", "app.auth", " run=7")
        assert STAMP.match(line)
    assert LINE_PATTERN.pattern == CONTRACT.pattern


def test_the_reader_still_parses_an_old_line_with_a_colonless_offset() -> None:
    old = "[2026-01-15T07:00:00-0500] INFO    app.runs run=3: download run start"
    match = CONTRACT.match(old)
    assert match is not None and match.group(1) == "2026-01-15T07:00:00-0500"
    assert CONTRACT.match("2026-01-15 INFO app.runs: no bracket") is None


def test_the_offset_is_written_with_a_colon() -> None:
    set_zone(ZoneInfo("Asia/Kolkata"))
    assert formatted("x").startswith("[2026-01-15T17:30:00+05:30] INFO    app.t: x")


@pytest.mark.parametrize(
    ("created", "stamp"),
    [(JANUARY, "2026-01-15T07:00:00-05:00"), (JULY, "2026-07-15T08:00:00-04:00")],
)
def test_new_york_lines_follow_daylight_saving(created: float, stamp: str) -> None:
    set_zone(ZoneInfo("America/New_York"))
    assert formatted("x", created).startswith(f"[{stamp}] ")
    assert utc_offset(created) == stamp[-6:]


def test_the_context_keys_come_in_order_and_unset_ones_are_left_out(tmp_path: Path) -> None:
    configure_logging(False, tmp_path / "log")
    request, op_token = current_request.set("1a2b3c4d"), current_op.set(op := Op("x"))
    actor, run = current_actor.set("user:3"), current_run.set(12)
    try:
        logging.getLogger("app.t").info("all four")
    finally:
        current_run.reset(run)
        current_actor.reset(actor)
        current_op.reset(op_token)
        current_request.reset(request)
    actor = current_actor.set("worker")
    try:
        logging.getLogger("app.t").info("one")
    finally:
        current_actor.reset(actor)
    logging.getLogger("app.t").info("none")
    found = [line.split("] ", 1)[1] for line in lines(tmp_path / "log" / "server.log")]
    assert found == [
        f"INFO    app.t req=1a2b3c4d op={op.id} actor=user:3 run=12: all four",
        "INFO    app.t actor=worker: one",
        "INFO    app.t: none",
    ]


def test_a_backslash_is_doubled_so_an_escaped_break_stays_readable() -> None:
    line = formatted("path=C:\\new\\x0a and a real\nbreak")
    assert line.endswith("path=C:\\\\new\\\\x0a and a real\\nbreak")


def test_terminal_controls_are_escaped_but_tab_and_printable_text_are_not() -> None:
    line = formatted("title=\x1b[2J\x9b2J\x7f\x85\tok\xa0\xe9")
    assert line.endswith("title=\\x1b[2J\\x9b2J\\x7f\\x85\tok\xa0\xe9")


def test_a_line_break_in_the_message_cannot_forge_a_line() -> None:
    [line] = formatted("title=" + "\n" + FORGED).split("\n")
    assert line.endswith("title=\\n" + FORGED)


def physical_lines_starting_a_line(text: str) -> list[str]:
    return [line for line in text.split("\n") if line.startswith("[")]


def test_a_line_break_in_exception_text_or_a_stack_cannot_forge_a_line() -> None:
    try:
        raise ValueError("boom\n" + FORGED)
    except ValueError:
        exc_info = sys.exc_info()
    text = formatted("failed", exc_info=exc_info, stack_info="Stack:\n" + FORGED)
    [first] = physical_lines_starting_a_line(text)
    assert first.endswith("app.t: failed")
    continued = text.split("\n")[1:]
    assert continued and all(line.startswith("\t") for line in continued)
    assert "\t" + FORGED in continued and "\tValueError: boom" in continued


def test_no_handler_or_traceback_shows_a_secret(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    set_redacted_values([SENTINEL_CONFIGURED])

    def log() -> None:
        for name in ("app.t", "app.auth"):
            logging.getLogger(name).warning("request %s", SENTINEL_TEXT)
        try:
            raise RuntimeError(SENTINEL_TEXT)
        except RuntimeError:
            logging.getLogger("app.auth").exception("crashed")

    outputs = every_handler(tmp_path, capsys, log)
    for output in outputs:
        assert "Traceback" in output and "crashed" in output
        shown = [value for value in HIDDEN if value in output]
        assert shown == []
    assert "new=bxs_*** old=nha_***" in outputs[1]
    assert "password=*** totp=***" in outputs[1]


@pytest.mark.parametrize(("value", "hidden"), [("short7c", False), ("eight8ch", True)])
def test_a_known_value_is_hidden_from_eight_characters_on(value: str, hidden: bool) -> None:
    set_redacted_values([value])
    line = formatted(f"word {value} word")
    assert (value not in line) is hidden
    assert ("word *** word" in line) is hidden


def test_redaction_leaves_the_context_keys_alone() -> None:
    actor = current_actor.set("token:5")
    try:
        record = logging.makeLogRecord({"name": "app.t", "msg": "seen token: SENTINELx0"})
        record.context = " actor=token:5"
        line = LineFormatter().format(record)
    finally:
        current_actor.reset(actor)
    assert " actor=token:5: seen token: ***" in line
    assert "SENTINELx0" not in line


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("Cookie: theme=dark; prefs=SENTINELprefs00", "Cookie: ***"),
        ("Authorization: Key SENTINELauthkey0", "Authorization: ***"),
        ("header Bearer SENTINELbearer0", "header Bearer ***"),
        ("new=bxs_SENTINELbxs0000 old=nha_SENTINELnha0000", "new=bxs_*** old=nha_***"),
        ("url=https://SENTINELuser:SENTINELpass@example.org/x", "url=https://***@example.org/x"),
        ("password=SENTINELpw00", "password=***"),
    ],
    ids=["cookie", "authorization", "bearer", "prefix", "url", "name"],
)
def test_each_rule_alone_hides_what_only_it_can_see(text: str, shown: str) -> None:
    line = formatted(text)
    assert "SENTINEL" not in line
    assert line.endswith(f"app.t: {shown}")
