# Standard library
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

# Third party
import pytest
from sqlalchemy.exc import OperationalError

# Internal
from app.core.config import ConfigError
from app.services import runtime as runtime_module
from app.services.runs import store
from app.services.runs.spec import TooManyIdsError
from app.services.runtime import QueueFullError, RunStateError
from tests.conftest import FakeClock
from tests.support import Server, log_in, restored_logging, serve


def test_closing_the_runtime_stops_the_worker_and_closes_every_client(
    tmp_path: Path, clock: FakeClock
) -> None:
    with restored_logging(), serve(tmp_path, clock) as running:
        runtime = running.runtime
        images, client = runtime.images, runtime.client
        assert not images._http.is_closed and not client._http.is_closed
        running.http.put("/api/settings/nhentai-api-key", json={"key": "k"})
        retired = client
        client = runtime.client
    assert images._http.is_closed
    assert client._http.is_closed and retired._http.is_closed
    assert runtime.worker.run_next() is False  # stopped: claims nothing more


@pytest.fixture
def server(tmp_path: Path, clock: FakeClock, caplog: pytest.LogCaptureFixture) -> Iterator[Server]:
    caplog.set_level(logging.INFO)
    with restored_logging(), serve(tmp_path, clock) as running:
        yield running


def warnings(caplog: pytest.LogCaptureFixture, start: str) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and r.getMessage().startswith(start)
    ]


def queue_full(*_args: Any) -> int:
    return runtime_module.MAX_QUEUED_RUNS


@pytest.mark.parametrize(
    ("ids", "overrides", "error", "error_type"),
    [
        ([300000], {}, QueueFullError, "QueueFullError"),
        ([300000], {"DOWNLOAD_WORKERS": 0}, ConfigError, "ConfigError"),
        (list(range(1, 100_002)), {}, TooManyIdsError, "TooManyIdsError"),
    ],
)
def test_each_refused_run_logs_one_warning_saying_why(
    server: Server,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    ids: list[int],
    overrides: dict[str, object],
    error: type[Exception],
    error_type: str,
) -> None:
    if error is QueueFullError:
        monkeypatch.setattr(store, "count_queued", queue_full)
    with pytest.raises(error):
        server.runtime.enqueue("download", ids, None, overrides)
    [line] = warnings(caplog, "run refused")
    assert line.startswith(f"run refused kind=download error_type={error_type} error=")
    assert store.count_queued(server.engine) == 0 or error is QueueFullError


def test_a_queued_run_logs_no_refusal(server: Server, caplog: pytest.LogCaptureFixture) -> None:
    server.runtime.enqueue("download", [300000], None, {})
    assert warnings(caplog, "run refused") == []


def test_cancelling_a_finished_run_logs_one_refusal_and_a_queued_one_none(
    server: Server, caplog: pytest.LogCaptureFixture
) -> None:
    done = server.add_run("done", finished_at="2026-12-26T00:01:00+00:00")
    queued = server.add_run("queued")
    server.runtime.cancel(queued)
    assert warnings(caplog, "run cancel refused") == []
    with pytest.raises(RunStateError):
        server.runtime.cancel(done)
    assert warnings(caplog, "run cancel refused") == [
        f"run cancel refused run_id={done} error_type=RunStateError error=run {done} is done"
    ]


def prune_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("prune ")]


def test_a_prune_logs_one_start_and_one_end_with_what_it_dropped(
    server: Server, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.clear()
    server.runtime.prune()
    [start, end] = prune_lines(caplog)
    assert start == "prune start"
    assert end.startswith("prune end outcome=success duration_ms=")
    assert end.endswith(" sessions=0 runs=0")


def test_a_prune_counts_the_ended_session_and_old_run_it_dropped(
    server: Server, caplog: pytest.LogCaptureFixture
) -> None:
    assert log_in(server.http).status_code == 204
    server.sql(
        "UPDATE app_token SET expires_at = '2000-01-01T00:00:00+00:00' WHERE kind = 'session'"
    )
    server.runtime.settings.update({"HISTORY_KEEP_DAYS": 0, "HISTORY_KEEP_RUNS": 1})
    for day in ("01", "02"):
        server.add_run("succeeded", finished_at=f"2026-01-{day}T00:00:00+00:00")
    caplog.clear()
    server.runtime.prune()
    [_start, end] = prune_lines(caplog)
    assert end.endswith(" sessions=1 runs=1")
    assert server.sql("SELECT COUNT(*) FROM app_token WHERE kind = 'session'") == [(0,)]
    assert server.sql("SELECT COUNT(*) FROM app_run") == [(1,)]


def test_a_prune_whose_database_fails_still_ends_once_and_failed(
    server: Server, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_args: Any) -> int:
        raise OperationalError("DELETE", {}, Exception("disk I/O error"))

    monkeypatch.setattr(runtime_module, "prune_sessions", broken)
    caplog.clear()
    server.runtime.prune()
    [start, end] = prune_lines(caplog)
    assert start == "prune start"
    assert "outcome=failed" in end and 'reason="session prune failed"' in end
    assert "runs=0" in end


def test_a_prune_applies_log_retention_with_the_settings_and_spares_running_runs(
    server: Server, caplog: pytest.LogCaptureFixture
) -> None:
    server.runtime.settings.update({"SERVER_LOG_FILES": 2, "LOG_MAX_MB": 1})
    running, queued = server.add_run("running"), server.add_run("queued")
    ended = server.add_run("succeeded", finished_at="2026-12-27T00:00:00+00:00")
    folder = server.settings.log_path
    (folder / "runs").mkdir(parents=True)
    for name in ("server.log", "server.log.2", "server.log.3", "2025-01-01.log"):
        (folder / name).write_bytes(b"x")
    for run_id in (running, queued, ended):
        (folder / "runs" / f"{run_id}.log").write_bytes(b"x" * 1024 * 1024)
    caplog.clear()
    server.runtime.prune()
    assert sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*.log*")) == [
        "2025-01-01.log",
        f"runs/{running}.log",
        f"runs/{queued}.log",
        "server.log",
        "server.log.2",
    ]
    ends = [m for m in prune_lines(caplog) if "end" in m]
    assert ends and all("outcome=success" in m for m in ends)
    assert any(
        r.getMessage().startswith("log retention end") and " deleted=2 " in r.getMessage()
        for r in caplog.records
    )


def test_the_run_being_worked_on_counts_as_running_even_once_its_row_has_ended(
    server: Server,
) -> None:
    ended = server.add_run("succeeded", finished_at="2026-12-27T00:00:00+00:00")
    assert server.runtime.active_runs() == set()
    server.runtime.worker._current = ended
    assert server.runtime.active_runs() == {ended}


def test_a_prune_that_cannot_tell_which_runs_are_running_keeps_every_log(
    server: Server, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_args: Any) -> set[int]:
        raise OperationalError("SELECT", {}, Exception("disk I/O error"))

    monkeypatch.setattr(store, "unfinished_ids", broken)
    folder = server.settings.log_path
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "server.log.9").write_bytes(b"x")
    caplog.clear()
    server.runtime.prune()
    [_start, end] = prune_lines(caplog)
    assert "outcome=failed" in end and 'reason="log retention skipped"' in end
    assert (folder / "server.log.9").exists()
    assert not any(r.getMessage() == "log retention start" for r in caplog.records)
