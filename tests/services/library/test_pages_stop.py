# Standard library
import logging
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from types import SimpleNamespace

# Third party
import httpx
import pytest

# Internal
from app.core.cancel import RunCancelledError
from app.core.logging import configure_logging, run_logging
from app.services.library import LibraryError, pages
from app.services.library.pages import Pause, download_pages
from app.services.nhentai.client import ImageClient
from tests.conftest import FakeCdn, FakeClock, ImagesFactory
from tests.support import restored_logging

CDN = ["https://i1.nhentai.net", "https://i2.nhentai.net", "https://i3.nhentai.net"]
MEDIA = 1563073


@pytest.fixture(autouse=True)
def quick_and_ordered(monkeypatch: pytest.MonkeyPatch) -> None:
    """Servers unshuffled, and the stop polled often so the tests stay quick."""

    def sample(population: Sequence[str], k: int) -> list[str]:
        return list(population)[:k]

    monkeypatch.setattr(pages, "random", SimpleNamespace(sample=sample))
    monkeypatch.setattr(pages, "STOP_POLL_SECONDS", 0.01)


@pytest.fixture
def gone_set(monkeypatch: pytest.MonkeyPatch) -> threading.Event:
    """Set once the gallery's own stop flag is set; only pages' Event class is swapped."""
    signal = threading.Event()

    class SignallingEvent(threading.Event):
        def set(self) -> None:
            super().set()
            signal.set()

    monkeypatch.setattr(
        pages, "threading", SimpleNamespace(Event=SignallingEvent, Lock=threading.Lock)
    )
    return signal


def run(
    images: ImageClient,
    work: Path,
    count: int,
    clock: FakeClock,
    *,
    workers: int,
    stop: threading.Event | None,
    sleep: Callable[[float], None] | None = None,
) -> list[str]:
    return download_pages(
        images,
        gallery_id=300000,
        media_id=MEDIA,
        page_exts=["jpg"] * count,
        work=work,
        cdn_servers=CDN,
        circumvent_load_balancer=False,
        workers=workers,
        pause=Pause(sleep or clock.sleep, clock),
        stop=stop,
    )


def number(request: httpx.Request) -> int:
    return int(request.url.path.rsplit("/", 1)[1].split(".")[0])


def test_a_stop_during_a_gallery_lets_pages_in_flight_finish_and_asks_for_no_other(
    make_images: ImagesFactory,
    clock: FakeClock,
    tmp_path: Path,
    gone_set: threading.Event,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    stop = threading.Event()
    both = threading.Barrier(2, timeout=5)
    cdn = FakeCdn()

    def handler(request: httpx.Request) -> httpx.Response:
        both.wait()
        if number(request) == 1:
            stop.set()
        # Still downloading when the stop is noticed; they answer once the gallery stopped.
        assert gone_set.wait(timeout=5)
        return cdn(request)

    with make_images(handler, workers=2) as images:
        with pytest.raises(RunCancelledError, match="gallery 300000: stopped between pages"):
            run(images, tmp_path, 10, clock, workers=2, stop=stop)
    assert sorted(number(r) for r in cdn.requests) == [1, 2]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["300000-00001.jpg", "300000-00002.jpg"]
    assert "pages stopped, the run was asked to stop id=300000 fetched=2 stopped=8" in caplog.text


def test_a_stop_already_set_asks_for_nothing_and_starts_nothing(
    make_images: ImagesFactory, clock: FakeClock, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    stop = threading.Event()
    stop.set()
    cdn = FakeCdn()
    with make_images(cdn) as images:
        with pytest.raises(RunCancelledError, match="gallery 300000: stopped before its pages"):
            run(images, tmp_path, 5, clock, workers=3, stop=stop)
    assert cdn.requests == []
    assert "pages download start" not in caplog.text
    assert list(tmp_path.iterdir()) == []


def test_a_stop_that_is_never_set_changes_nothing(
    make_images: ImagesFactory, clock: FakeClock, tmp_path: Path
) -> None:
    cdn = FakeCdn()
    with make_images(cdn) as images:
        names = run(images, tmp_path, 6, clock, workers=3, stop=threading.Event())
    assert names == [f"300000-0000{n}.jpg" for n in range(1, 7)]
    assert len(cdn.requests) == 6


def test_a_stop_during_a_pause_still_prevents_the_next_try(
    make_images: ImagesFactory, clock: FakeClock, tmp_path: Path, gone_set: threading.Event
) -> None:
    stop = threading.Event()
    cdn = FakeCdn()
    cdn.script(
        f"https://i.nhentai.net/galleries/{MEDIA}/1.jpg",
        httpx.Response(503, headers={"Retry-After": "30"}),
    )

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        stop.set()
        assert gone_set.wait(timeout=5)

    with make_images(cdn, workers=1) as images:
        with pytest.raises(RunCancelledError):
            run(images, tmp_path, 1, clock, workers=1, stop=stop, sleep=sleep)
    assert clock.sleeps == [30.0]
    assert len(cdn.requests) == 1
    assert list(tmp_path.iterdir()) == []


def test_a_stop_after_a_404_reports_the_404_not_a_cancel(
    make_images: ImagesFactory, clock: FakeClock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    looked = threading.Event()

    class WatchedStop(threading.Event):
        def is_set(self) -> bool:
            flag = super().is_set()
            if flag:
                looked.set()
            return flag

    stop = WatchedStop()

    class StopAfterGone(threading.Event):
        def set(self) -> None:
            super().set()
            stop.set()
            # The 404 page stays unfinished until the gallery loop has seen the stop.
            assert looked.wait(timeout=5)

    monkeypatch.setattr(
        pages, "threading", SimpleNamespace(Event=StopAfterGone, Lock=threading.Lock)
    )
    cdn = FakeCdn()
    cdn.broken[f"/galleries/{MEDIA}/1.jpg"] = 404
    with make_images(cdn, workers=1) as images:
        with pytest.raises(LibraryError, match="3 of 3 pages missing") as caught:
            run(images, tmp_path, 3, clock, workers=1, stop=stop)
    assert not isinstance(caught.value, RunCancelledError)
    assert "is not on the image servers (HTTP 404)" in str(caught.value)
    assert stop.is_set()
    assert [number(r) for r in cdn.requests] == [1]


def test_a_line_logged_by_a_page_thread_lands_in_the_run_file(
    make_images: ImagesFactory, clock: FakeClock, tmp_path: Path
) -> None:
    cdn = FakeCdn()
    cdn.script(f"https://i.nhentai.net/galleries/{MEDIA}/1.jpg", httpx.Response(500))
    with restored_logging():
        configure_logging(False, tmp_path / "log")
        (tmp_path / "work").mkdir()
        with make_images(cdn, workers=2) as images, run_logging(7, tmp_path / "log"):
            run(images, tmp_path / "work", 2, clock, workers=2, stop=threading.Event())
    lines = (tmp_path / "log" / "runs" / "7.log").read_text(encoding="utf-8").splitlines()
    tries = [line for line in lines if "page try failed" in line]
    assert len(tries) == 1
    assert " app.services.library.pages run=7: page try failed page=300000-00001.jpg" in tries[0]


def test_pages_in_flight_together_each_run_in_their_own_context(
    make_images: ImagesFactory, clock: FakeClock, tmp_path: Path
) -> None:
    # A context cannot be entered by two threads at once, so one copy shared by a gallery's
    # pages would fail the second page that starts while the first is still downloading.
    both = threading.Barrier(2, timeout=5)
    cdn = FakeCdn()

    def handler(request: httpx.Request) -> httpx.Response:
        both.wait()
        return cdn(request)

    with make_images(handler, workers=2) as images, run_logging(8, tmp_path / "log"):
        names = run(images, tmp_path, 2, clock, workers=2, stop=None)
    assert len(names) == 2 and len(cdn.requests) == 2
