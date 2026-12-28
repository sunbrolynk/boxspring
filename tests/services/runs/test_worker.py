# Standard library
import logging
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

# Third party
import httpx
import pytest

# Internal
from app.services.runs import store, worker
from app.services.runs.worker import Worker
from tests.conftest import FakeCdn, FakeClock
from tests.support import Server, restored_logging, serve


@pytest.fixture
def server(tmp_path: Path, clock: FakeClock, caplog: pytest.LogCaptureFixture) -> Iterator[Server]:
    caplog.set_level(logging.INFO)
    with restored_logging(), serve(tmp_path, clock, DOWNLOAD_WORKERS="1") as running:
        yield running


def queue(server: Server, ids: list[int], kind: str = "metadata") -> int:
    response = server.http.post("/api/v1/runs", json={"kind": kind, "ids": ids})
    assert response.status_code == 201
    run_id: int = response.json()["id"]
    return run_id


def status(server: Server, run_id: int) -> str:
    value: str = server.http.get(f"/api/v1/runs/{run_id}").json()["status"]
    return value


def test_the_oldest_queued_run_goes_first_and_an_empty_queue_runs_nothing(server: Server) -> None:
    first, second = queue(server, [300000]), queue(server, [500000])
    assert server.runtime.worker.run_next() is True
    assert (status(server, first), status(server, second)) == ("succeeded", "queued")
    assert server.api.paths == ["galleries/300000"]
    assert server.runtime.worker.run_next() is True
    assert server.runtime.worker.run_next() is False
    assert status(server, second) == "succeeded"


@pytest.mark.parametrize(
    ("source", "options"),
    [
        ('{"ids": "300000"}', '{"overrides": {}}'),
        ('{"ids": [0]}', '{"overrides": {}}'),
        ("not json", '{"overrides": {}}'),
        ('{"ids": [1]}', '{"overrides": {"library_path": "/elsewhere"}}'),
        ('{"ids": [1]}', '{"overrides": {"download_workers": 99}}'),
        ('{"ids": [1]}', "[]"),
    ],
)
def test_a_stored_run_that_no_longer_checks_out_fails_without_a_request(
    server: Server, caplog: pytest.LogCaptureFixture, source: str, options: str
) -> None:
    run_id = server.add_run("queued", kind="metadata", source=source, options=options)
    assert server.runtime.worker.run_next() is True
    run = server.http.get(f"/api/v1/runs/{run_id}").json()
    assert run["status"] == "failed" and run["error"]
    assert server.api.requests == []
    assert f"run refused run_id={run_id}" in caplog.text


def test_an_error_outside_the_run_loop_fails_that_run_only(
    server: Server, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("bug")

    monkeypatch.setattr(worker, "execute", broken)
    run_id = queue(server, [300000])
    assert server.runtime.worker.run_next() is True
    run = server.http.get(f"/api/v1/runs/{run_id}").json()
    assert (run["status"], run["error"]) == (
        "failed",
        "unexpected RuntimeError; the log holds the traceback",
    )
    assert "metadata run stopped unexpectedly error_type=RuntimeError" in caplog.text


def test_a_failing_step_does_not_end_the_worker_thread_and_stop_joins_it(
    server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(worker, "FAILURE_BACKOFF_SECONDS", 0.01)
    monkeypatch.setattr(worker, "IDLE_POLL_SECONDS", 0.01)
    real_claim = store.claim_next
    calls: list[int] = []
    finished = threading.Event()

    def claim(engine: object) -> object:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("database hiccup")
        return real_claim(engine)  # type: ignore[arg-type]

    monkeypatch.setattr(store, "claim_next", claim)
    run_id = queue(server, [300000])
    real_after = server.runtime.housekeeping

    def after() -> None:
        real_after()
        finished.set()

    thread_worker = Worker(
        server.engine,
        server.runtime.settings,
        lambda: server.runtime.client,
        server.runtime.images,
        server.runtime.pause,
        after,
    )
    thread_worker.start()
    try:
        assert finished.wait(timeout=10)
    finally:
        thread_worker.stop(5)
    assert thread_worker._thread is not None and not thread_worker._thread.is_alive()
    assert status(server, run_id) == "succeeded"


def test_after_each_run_the_history_is_pruned(server: Server) -> None:
    server.http.patch("/api/v1/settings", json={"HISTORY_KEEP_DAYS": 0, "HISTORY_KEEP_RUNS": 1})
    old = server.add_run("succeeded", finished_at="2026-01-01T00:00:00+00:00")
    run_id = queue(server, [300000])
    server.runtime.worker.run_next()
    assert server.sql("SELECT id FROM app_run ORDER BY id") == [(run_id,)]
    assert old not in [i for (i,) in server.sql("SELECT id FROM app_run")]


def test_a_key_change_closes_the_old_client_only_after_the_next_run(server: Server) -> None:
    old = server.runtime.client
    server.http.put("/api/v1/settings/nhentai-api-key", json={"key": "a-new-key"})
    new = server.runtime.client
    assert new is not old
    assert not old._http.is_closed
    queue(server, [300000])
    server.runtime.worker.run_next()
    assert old._http.is_closed and not new._http.is_closed
    assert server.api.requests[-1].headers["Authorization"] == "Key a-new-key"


def test_a_cancel_through_the_api_stops_a_download_in_the_middle_of_its_gallery(
    tmp_path: Path, clock: FakeClock
) -> None:
    in_flight, release = threading.Event(), threading.Event()
    cdn = FakeCdn()

    def handler(request: httpx.Request) -> httpx.Response:
        in_flight.set()
        assert release.wait(timeout=10)
        return cdn(request)

    with restored_logging(), serve(tmp_path, clock, cdn=handler, DOWNLOAD_WORKERS="1") as running:  # type: ignore[arg-type]
        run_id = queue(running, [300000, 500000], kind="download")
        runner = threading.Thread(target=running.runtime.worker.run_next)
        runner.start()
        try:
            assert in_flight.wait(timeout=10)
            response = running.http.post(f"/api/v1/runs/{run_id}/cancel")
            assert (response.status_code, response.json()["status"]) == (200, "running")
        finally:
            release.set()
            runner.join(timeout=30)
        run = running.http.get(f"/api/v1/runs/{run_id}").json()
        items = running.sql("SELECT gallery_id, status FROM app_run_item ORDER BY position")
        assert run["status"] == "cancelled"
        assert items == [(300000, "interrupted"), (500000, "pending")]
        # The freed page worker may take one queued page before the stop is seen; never more.
        assert 1 <= len(cdn.requests) <= 2
        pages = sorted(p.name for p in (tmp_path / "library" / "300000").iterdir())
        assert pages == [f"300000-0000{n}.jpg" for n in range(1, len(cdn.requests) + 1)]
        assert running.api.paths == ["cdn", "galleries/300000"]
        assert running.http.post(f"/api/v1/runs/{run_id}/cancel").status_code == 409


def run_row(server: Server, run_id: int) -> tuple[Any, ...]:
    [row] = server.sql(
        "SELECT status, ids_total, saved, skipped, not_found, failed, started_at, error "
        "FROM app_run WHERE id = ?",
        run_id,
    )
    return row


def done_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if " run done " in r.getMessage()]


def test_a_shutdown_after_a_gallery_began_leaves_the_run_interrupted(
    tmp_path: Path, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    in_flight, release = threading.Event(), threading.Event()
    cdn = FakeCdn()

    def handler(request: httpx.Request) -> httpx.Response:
        in_flight.set()
        assert release.wait(timeout=10)
        return cdn(request)

    with restored_logging(), serve(tmp_path, clock, cdn=handler, DOWNLOAD_WORKERS="1") as running:  # type: ignore[arg-type]
        run_id = queue(running, [300000, 500000], kind="download")
        runner = threading.Thread(target=running.runtime.worker.run_next)
        runner.start()
        try:
            assert in_flight.wait(timeout=10)
            running.runtime.worker.stop(0)
        finally:
            release.set()
            runner.join(timeout=30)
        assert run_row(running, run_id)[0] == "interrupted"
        items = running.sql("SELECT gallery_id, status FROM app_run_item ORDER BY position")
        assert items == [(300000, "interrupted"), (500000, "pending")]
        assert running.runtime.worker.run_next() is False
    [line] = done_lines(caplog)
    assert line.startswith("download run done") and line.endswith("outcome=interrupted")


def test_a_shutdown_before_any_gallery_puts_the_run_back_in_the_queue(
    server: Server, caplog: pytest.LogCaptureFixture
) -> None:
    run_id = queue(server, [300000], kind="download")
    server.api.on_request = lambda path: server.runtime.worker.stop(0) if path == "cdn" else None
    assert server.runtime.worker.run_next() is True
    assert run_row(server, run_id) == ("queued", 0, 0, 0, 0, 0, None, None)
    assert server.sql("SELECT count(*) FROM app_run_item") == [(0,)]
    assert server.runtime.worker.run_next() is False
    assert done_lines(caplog)[-1].endswith("outcome=interrupted")
    assert f"run put back in the queue run_id={run_id}" in caplog.text
    server.api.on_request = lambda _path: None
    restarted = Worker(
        server.engine,
        server.runtime.settings,
        lambda: server.runtime.client,
        server.runtime.images,
        server.runtime.pause,
        lambda: None,
    )
    assert restarted.run_next() is True
    assert run_row(server, run_id)[0] == "succeeded"
    assert server.sql("SELECT status FROM app_run_item") == [("saved",)]


def test_nothing_is_claimed_once_the_worker_is_stopped(server: Server) -> None:
    run_id = queue(server, [300000])
    server.runtime.worker.stop(0)
    assert server.runtime.worker.run_next() is False
    assert status(server, run_id) == "queued"
    assert server.api.requests == []


def test_a_stored_run_refused_at_start_gets_one_start_and_one_done_line(
    server: Server, caplog: pytest.LogCaptureFixture
) -> None:
    run_id = server.add_run("queued", kind="metadata", source='{"ids": []}')
    server.runtime.worker.run_next()
    messages = [r.getMessage() for r in caplog.records]
    assert messages.count("metadata run start") == 1
    assert len(done_lines(caplog)) == 1 and done_lines(caplog)[0].endswith("outcome=failed")
    log_file = server.settings.log_path / "runs" / f"{run_id}.log"
    assert "run refused" in log_file.read_text(encoding="utf-8")
