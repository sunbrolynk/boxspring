# Standard library
import logging
import re
import threading
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

# Third party
import httpx
import pytest
from sqlalchemy import Engine

# Internal
from app.core.cancel import RunCancelledError
from app.core.config import Settings
from app.core.logging import Op, bound
from app.db.adopt import prepare_database
from app.services.library import LibraryError
from app.services.library.archive import Outcome
from app.services.nhentai.client import BlockedError, ImageClient, NhentaiClient
from app.services.runs import execute as execute_module
from app.services.runs import store
from app.services.runs.execute import RunOutcome, RunResult, Tools, execute, log_run_done
from app.services.runs.spec import RunSpec
from tests.conftest import FakeCdn, FakeClock, rows
from tests.support import Nhentai, settings_for


@dataclass
class Bench:
    engine: Engine
    settings: Settings
    client: NhentaiClient
    images: ImageClient
    db: Path
    api: Nhentai
    archived: list[dict[str, Any]] = field(default_factory=list)

    def run(
        self,
        ids: tuple[int, ...],
        archive: Callable[[int], Outcome],
        *,
        kind: str = "download",
        stop: threading.Event | None = None,
        record: bool = True,
    ) -> tuple[RunResult, int | None]:
        spec = RunSpec(kind, ids=ids)  # type: ignore[arg-type]
        run_id = store.create_run(self.engine, spec, self.settings, "api") if record else None

        def archive_tool(gallery_id: int, **kwargs: Any) -> Outcome:
            self.archived.append(kwargs)
            return archive(gallery_id)

        def fetch_tool(_client: object, _engine: object, gallery_id: int) -> bool:
            return archive(gallery_id) is not Outcome.NOT_FOUND

        tools = Tools(
            fetch=fetch_tool,
            archive=archive_tool,
            image_client=lambda _workers: nullcontext(self.images),
        )
        with bound(Op(f"{kind} run")):
            result = execute(
                spec,
                self.settings,
                engine=self.engine,
                client=self.client,
                run_id=run_id,
                stop=stop,
                tools=tools,
            )
        return result, run_id

    def items(self, run_id: int | None) -> list[tuple[int, str]]:
        return rows(
            self.db,
            f"SELECT gallery_id, status FROM app_run_item WHERE run_id = {run_id} ORDER BY position",
        )

    def run_row(self, run_id: int | None) -> tuple[Any, ...]:
        [row] = rows(
            self.db,
            "SELECT status, ids_total, saved, skipped, not_found, failed, error "
            f"FROM app_run WHERE id = {run_id}",
        )
        return row


@pytest.fixture(autouse=True)
def info_logs(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)


@pytest.fixture
def bench(tmp_path: Path, clock: FakeClock) -> Iterator[Bench]:
    settings = settings_for(tmp_path)
    engine = prepare_database(settings.database_path)
    api = Nhentai()
    client = NhentaiClient(transport=httpx.MockTransport(api), clock=clock, sleep=clock.sleep)
    images = ImageClient(1, transport=httpx.MockTransport(FakeCdn()), clock=clock)
    with client, images:
        yield Bench(engine, settings, client, images, settings.database_path, api)
    engine.dispose()


@pytest.mark.parametrize("record", [True, False])
def test_each_gallery_is_archived_under_the_run_it_belongs_to(bench: Bench, record: bool) -> None:
    _result, run_id = bench.run((1, 2), lambda _gallery_id: Outcome.SAVED, record=record)
    assert [kwargs["run_id"] for kwargs in bench.archived] == [run_id, run_id]
    assert (run_id is None) is not record


def scripted(**answers: Outcome | BaseException) -> Callable[[int], Outcome]:
    """An archive step answering by gallery id (g1, g2, ...); anything unlisted is saved."""

    def archive(gallery_id: int) -> Outcome:
        answer = answers.get(f"g{gallery_id}", Outcome.SAVED)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    return archive


def end_lines(caplog: pytest.LogCaptureFixture, kind: str) -> tuple[list[str], list[str]]:
    messages = [r.getMessage() for r in caplog.records if r.name == "app.services.runs.execute"]
    starts = [m for m in messages if m == f"{kind} run start"]
    dones = [
        re.sub(r" duration_ms=\d+ ", " ", m) for m in messages if m.startswith(f"{kind} run done")
    ]
    return starts, dones


def test_every_gallery_outcome_is_recorded_on_its_item_and_counted_on_the_run(
    bench: Bench, caplog: pytest.LogCaptureFixture
) -> None:
    archive = scripted(g2=Outcome.SKIPPED, g3=Outcome.NOT_FOUND, g4=LibraryError("disk"))
    result, run_id = bench.run((1, 2, 3, 4), archive)
    assert result.outcome is RunOutcome.FAILED and result.outcome.exit_code == 1
    assert bench.items(run_id) == [(1, "saved"), (2, "skipped"), (3, "not_found"), (4, "failed")]
    assert bench.run_row(run_id) == ("failed", 4, 1, 1, 1, 1, None)
    assert end_lines(caplog, "download") == (
        ["download run start"],
        [
            "download run done ids=4 truncated=False "
            "saved=1 skipped=1 not_found=1 failed=1 outcome=failed"
        ],
    )


def test_a_run_with_no_failure_succeeds_and_exits_0(bench: Bench) -> None:
    result, run_id = bench.run((1, 2), scripted(g2=Outcome.NOT_FOUND))
    assert (result.outcome, result.outcome.exit_code) == (RunOutcome.FINISHED, 0)
    assert bench.run_row(run_id) == ("succeeded", 2, 1, 0, 1, 0, None)


def test_a_run_stopping_error_fails_its_gallery_and_leaves_the_rest_pending(
    bench: Bench, caplog: pytest.LogCaptureFixture
) -> None:
    result, run_id = bench.run((1, 2, 3), scripted(g2=BlockedError("galleries/2: blocked")))
    assert result.outcome is RunOutcome.FAILED
    assert bench.items(run_id) == [(1, "saved"), (2, "failed"), (3, "pending")]
    assert bench.run_row(run_id) == ("failed", 3, 1, 0, 0, 2, "galleries/2: blocked")
    assert "; 2 galleries not fetched" in caplog.text
    assert len(end_lines(caplog, "download")[1]) == 1


def test_ctrl_c_marks_the_gallery_interrupted_the_run_cancelled_and_exits_130(
    bench: Bench, caplog: pytest.LogCaptureFixture
) -> None:
    result, run_id = bench.run((1, 2, 3), scripted(g2=KeyboardInterrupt()))
    assert (result.outcome, result.outcome.exit_code) == (RunOutcome.CANCELLED, 130)
    assert bench.items(run_id) == [(1, "saved"), (2, "interrupted"), (3, "pending")]
    assert bench.run_row(run_id)[0] == "cancelled"
    starts, dones = end_lines(caplog, "download")
    assert len(starts) == 1 and len(dones) == 1 and dones[0].endswith("outcome=cancelled")
    assert "Traceback" not in caplog.text


def test_a_stop_between_galleries_cancels_before_the_next_one_starts(
    bench: Bench, caplog: pytest.LogCaptureFixture
) -> None:
    stop = threading.Event()

    def archive(gallery_id: int) -> Outcome:
        stop.set()
        return Outcome.SAVED

    result, run_id = bench.run((1, 2, 3), archive, stop=stop)
    assert result.outcome is RunOutcome.CANCELLED
    assert bench.items(run_id) == [(1, "saved"), (2, "pending"), (3, "pending")]
    assert bench.run_row(run_id) == (
        "cancelled",
        3,
        1,
        0,
        0,
        0,
        "stop requested; the remaining galleries were not tried",
    )
    assert end_lines(caplog, "download")[1][0].endswith("outcome=cancelled")


def test_without_a_stop_every_gallery_runs(bench: Bench) -> None:
    stop = threading.Event()
    result, run_id = bench.run((1, 2), scripted(), stop=stop)
    assert result.outcome is RunOutcome.FINISHED
    assert bench.items(run_id) == [(1, "saved"), (2, "saved")]


def test_a_stop_inside_a_gallery_marks_it_interrupted_and_cancels_the_run(bench: Bench) -> None:
    stopped = RunCancelledError("gallery 2: stopped between pages")
    result, run_id = bench.run((1, 2, 3), scripted(g2=stopped))
    assert result.outcome is RunOutcome.CANCELLED
    assert bench.items(run_id) == [(1, "saved"), (2, "interrupted"), (3, "pending")]
    assert bench.run_row(run_id)[6] == "gallery 2: stopped between pages"


def test_an_unexpected_error_fails_the_gallery_and_the_run_and_exits_3(
    bench: Bench, caplog: pytest.LogCaptureFixture
) -> None:
    result, run_id = bench.run((1, 2), scripted(g1=RuntimeError("bug")))
    assert (result.outcome, result.outcome.exit_code) == (RunOutcome.CRASHED, 3)
    assert bench.items(run_id) == [(1, "failed"), (2, "pending")]
    assert bench.run_row(run_id)[0] == "failed"
    assert bench.run_row(run_id)[6] == "unexpected RuntimeError; the log holds the traceback"
    starts, dones = end_lines(caplog, "download")
    assert len(starts) == 1 and len(dones) == 1 and dones[0].endswith("outcome=crashed")
    assert "download run stopped unexpectedly error_type=RuntimeError" in caplog.text


def test_an_unreadable_id_file_is_a_setup_failure_exiting_2(
    bench: Bench, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    spec = RunSpec("download", id_file=tmp_path / "absent.txt")
    run_id = store.create_run(bench.engine, spec, bench.settings, "cli")
    with bound(Op("download run")):
        result = execute(
            spec, bench.settings, engine=bench.engine, client=bench.client, run_id=run_id
        )
    assert (result.outcome, result.outcome.exit_code) == (RunOutcome.SETUP_FAILED, 2)
    assert bench.run_row(run_id)[0] == "failed"
    assert bench.api.requests == []
    assert len(end_lines(caplog, "download")[1]) == 1


def test_a_metadata_run_records_saved_and_not_found(bench: Bench) -> None:
    result, run_id = bench.run((1, 2), scripted(g2=Outcome.NOT_FOUND), kind="metadata")
    assert result.outcome is RunOutcome.FINISHED
    assert bench.items(run_id) == [(1, "saved"), (2, "not_found")]
    assert bench.api.requests == []  # no image servers for metadata


def test_without_a_run_id_nothing_is_recorded(bench: Bench) -> None:
    result, run_id = bench.run((1,), scripted(), record=False)
    assert run_id is None and result.outcome is RunOutcome.FINISHED
    assert rows(bench.db, "SELECT count(*) FROM app_run") == [(0,)]
    assert rows(bench.db, "SELECT count(*) FROM app_run_item") == [(0,)]


@pytest.mark.parametrize(("held", "slow"), [(300.0, False), (300.001, True)])
def test_only_a_gallery_over_five_minutes_warns(
    bench: Bench,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    held: float,
    slow: bool,
) -> None:
    readings = iter([0.0, held])
    monkeypatch.setattr(execute_module, "time", SimpleNamespace(monotonic=lambda: next(readings)))
    bench.run((300000,), scripted())
    warned = [r.getMessage() for r in caplog.records if r.getMessage().startswith("gallery slow")]
    assert warned == (["gallery slow id=300000 duration_ms=300001"] if slow else [])


def test_skipped_and_not_found_each_land_in_their_own_column(
    bench: Bench, caplog: pytest.LogCaptureFixture
) -> None:
    archive = scripted(g1=Outcome.SKIPPED, g2=Outcome.SKIPPED, g3=Outcome.NOT_FOUND)
    _result, run_id = bench.run((1, 2, 3, 4), archive)
    assert bench.run_row(run_id) == ("succeeded", 4, 1, 2, 1, 0, None)
    [done] = end_lines(caplog, "download")[1]
    assert " saved=1 skipped=2 not_found=1 failed=0 " in done


def test_a_run_done_line_without_an_operation_to_time_is_refused() -> None:
    with pytest.raises(RuntimeError, match="no operation is running"):
        log_run_done("download", RunResult(ids=[1]))
