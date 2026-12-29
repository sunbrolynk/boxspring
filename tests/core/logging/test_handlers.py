# Standard library
import importlib
import logging
import os
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

# Third party
import pytest

# Internal
from app.core.logging import configure_logging, prepared, set_rotation, set_zone
from tests.core.logging.conftest import lines

handlers = importlib.import_module("app.core.logging.handlers")
NEW_YORK = ZoneInfo("America/New_York")


def at(text: str) -> float:
    """A New York wall-clock time as Unix seconds."""
    return datetime.fromisoformat(text).replace(tzinfo=NEW_YORK).timestamp()


def test_every_sign_in_event_reaches_security_log_and_server_log_and_nothing_else_does(
    tmp_path: Path,
) -> None:
    configure_logging(False, tmp_path / "log")
    logging.getLogger("app.auth").warning("login failed reason=wrong_password")
    logging.getLogger("app.auth.gate").info("token created token_id=3")
    logging.getLogger("app.runs").info("download run start")
    logging.getLogger("app.authors").info("not an auth logger")
    security = [line.split(": ", 1)[1] for line in lines(tmp_path / "log" / "security.log")]
    server = [line.split(": ", 1)[1] for line in lines(tmp_path / "log" / "server.log")]
    assert security == ["login failed reason=wrong_password", "token created token_id=3"]
    assert server == [
        "login failed reason=wrong_password",
        "token created token_id=3",
        "download run start",
        "not an auth logger",
    ]


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The wall clock security.log's handler reads, New York time, moved by the test."""
    fake = SimpleNamespace(now=at("2026-01-15T20:00:00"))
    monkeypatch.setattr(handlers, "time", SimpleNamespace(time=lambda: fake.now))
    set_zone(NEW_YORK)
    return fake


def write(handler: logging.Handler, created: float, message: str) -> None:
    record = logging.makeLogRecord({"name": "app.auth", "msg": message, "levelname": "INFO"})
    record.created = created
    handler.handle(record)


def test_security_log_rolls_at_midnight_in_the_log_zone_into_the_day_it_holds(
    tmp_path: Path, clock: SimpleNamespace
) -> None:
    path = tmp_path / "security.log"
    handler = prepared(handlers.DailyFileHandler(path))
    try:
        # 04:59 UTC: past midnight in London, still the 15th in New York.
        write(handler, at("2026-01-15T23:59:59"), "late on the 15th")
        assert not (tmp_path / "security.log.2026-01-15").exists()
        clock.now = at("2026-01-16T00:00:01")
        write(handler, clock.now, "early on the 16th")
    finally:
        handler.close()
    held = [line.split(": ", 1)[1] for line in lines(tmp_path / "security.log.2026-01-15")]
    assert held == ["late on the 15th"]
    assert [line.split(": ", 1)[1] for line in lines(path)] == ["early on the 16th"]
    assert lines(path)[0].startswith("[2026-01-16T00:00:01-05:00] ")


@pytest.fixture
def system_zone() -> Iterator[None]:
    """TZ, and the system zone it sets, put back after the test."""
    before = os.environ.get("TZ")
    try:
        yield
    finally:
        if before is None:
            del os.environ["TZ"]
        else:
            os.environ["TZ"] = before
        time.tzset()


# Santiago ends DST at 24:00 on 2026-04-04 and starts it by skipping 00:00 on 2026-09-06;
# Havana repeats 00:00 to 01:00 on 2026-11-01. Each next day starts at 04:00 UTC.
@pytest.mark.parametrize("stored", [True, False], ids=["stored zone", "system zone"])
@pytest.mark.parametrize(
    ("zone", "noon", "next_day"),
    [
        ("America/Santiago", "2026-04-04T12:00:00-03:00", datetime(2026, 4, 5, 4, tzinfo=UTC)),
        ("America/Santiago", "2026-09-05T12:00:00-04:00", datetime(2026, 9, 6, 4, tzinfo=UTC)),
        ("America/Havana", "2026-10-31T12:00:00-04:00", datetime(2026, 11, 1, 4, tzinfo=UTC)),
    ],
)
def test_the_day_ends_at_the_first_instant_of_the_next_local_date_across_a_midnight_dst_change(
    system_zone: None, stored: bool, zone: str, noon: str, next_day: datetime
) -> None:
    os.environ["TZ"] = zone
    time.tzset()
    set_zone(ZoneInfo(zone) if stored else None)
    timestamp = datetime.fromisoformat(noon).timestamp()
    assert handlers._day_of(timestamp) == (noon[:10], next_day.timestamp())


def test_a_file_left_by_an_earlier_start_rolls_under_the_day_it_was_last_written(
    tmp_path: Path, clock: SimpleNamespace
) -> None:
    path = tmp_path / "security.log"
    path.write_text("[2026-01-10T12:00:00-05:00] INFO    app.auth: old line\n", encoding="utf-8")
    written = at("2026-01-10T12:00:00")
    os.utime(path, (written, written))
    handler = prepared(handlers.DailyFileHandler(path))
    try:
        write(handler, clock.now, "today")
    finally:
        handler.close()
    assert [line.split(": ", 1)[1] for line in lines(tmp_path / "security.log.2026-01-10")] == [
        "old line"
    ]
    assert [line.split(": ", 1)[1] for line in lines(path)] == ["today"]


def test_new_rotation_limits_reach_the_running_server_log(tmp_path: Path) -> None:
    configure_logging(False, tmp_path / "log")
    set_rotation(1234, 2)
    [server] = [h for h in logging.getLogger().handlers if type(h) is RotatingFileHandler]
    assert (server.maxBytes, server.backupCount) == (1234, 2)
    configure_logging(False, tmp_path / "again")
    [again] = [h for h in logging.getLogger().handlers if type(h) is RotatingFileHandler]
    assert (again.maxBytes, again.backupCount) == (1234, 2)


def test_a_rollover_never_overwrites_a_day_file_already_there(
    tmp_path: Path, clock: SimpleNamespace
) -> None:
    path = tmp_path / "security.log"
    kept = tmp_path / "security.log.2026-01-15"
    kept.write_text("[2026-01-15T09:00:00-05:00] INFO    app.auth: kept line\n", encoding="utf-8")
    handler = prepared(handlers.DailyFileHandler(path))
    try:
        write(handler, at("2026-01-15T23:00:00"), "late on the 15th")
        clock.now = at("2026-01-16T00:00:01")
        write(handler, clock.now, "early on the 16th")
    finally:
        handler.close()
    assert [line.split(": ", 1)[1] for line in lines(kept)] == ["kept line"]
    assert [line.split(": ", 1)[1] for line in lines(path)] == [
        "late on the 15th",
        "early on the 16th",
    ]


def test_a_handler_built_before_the_zone_was_known_rolls_at_the_zones_midnight(
    tmp_path: Path, clock: SimpleNamespace
) -> None:
    set_zone(ZoneInfo("UTC"))
    clock.now = at("2026-01-15T18:00:00")  # 23:00 UTC, an hour before UTC midnight
    path = tmp_path / "security.log"
    handler = prepared(handlers.DailyFileHandler(path))
    try:
        set_zone(NEW_YORK)
        write(handler, clock.now, "six in the evening")
        assert handler.next_day == at("2026-01-16T00:00:00")
        clock.now = at("2026-01-15T19:30:00")  # past UTC midnight, still the 15th here
        write(handler, clock.now, "half past seven")
        assert not (tmp_path / "security.log.2026-01-15").exists()
        clock.now = at("2026-01-16T00:00:01")
        write(handler, clock.now, "just past midnight")
    finally:
        handler.close()
    held = [line.split(": ", 1)[1] for line in lines(tmp_path / "security.log.2026-01-15")]
    assert held == ["six in the evening", "half past seven"]
    assert [line.split(": ", 1)[1] for line in lines(path)] == ["just past midnight"]


def test_each_midnight_starts_a_new_day_file_holding_only_that_day(
    tmp_path: Path, clock: SimpleNamespace
) -> None:
    path = tmp_path / "security.log"
    handler = prepared(handlers.DailyFileHandler(path))
    try:
        for moment, message in (
            ("2026-01-15T23:00:00", "the 15th"),
            ("2026-01-16T00:00:01", "early on the 16th"),
            ("2026-01-16T23:59:59", "late on the 16th"),
            ("2026-01-17T00:00:01", "the 17th"),
        ):
            clock.now = at(moment)
            write(handler, clock.now, message)
    finally:
        handler.close()

    def held(name: str) -> list[str]:
        return [line.split(": ", 1)[1] for line in lines(tmp_path / name)]

    assert held("security.log.2026-01-15") == ["the 15th"]
    assert held("security.log.2026-01-16") == ["early on the 16th", "late on the 16th"]
    assert held("security.log") == ["the 17th"]


def test_a_name_that_is_not_utf8_is_written_escaped_instead_of_losing_the_line(
    tmp_path: Path,
) -> None:
    configure_logging(False, tmp_path / "log")
    logging.getLogger("app.library").warning("stray name=%s", "bad\udce9name")
    logging.getLogger("app.library").warning("next line")
    server = [line.split(": ", 1)[1] for line in lines(tmp_path / "log" / "server.log")]
    assert server[-2:] == ["stray name=bad\\udce9name", "next line"]
