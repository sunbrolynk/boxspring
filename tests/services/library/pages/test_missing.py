# Standard library
import logging
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

# Third party
import httpx
import pytest

# Internal
from app.services.library import LibraryError, pages
from app.services.library.pages import Pause, download_pages
from tests.conftest import FakeCdn, FakeClock, ImagesFactory
from tests.services.library.pages.conftest import CDN, MEDIA, run


def test_a_page_mid_retry_makes_no_further_request_once_another_page_404ed(
    make_images: ImagesFactory,
    clock: FakeClock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stopped = threading.Event()

    class SignallingEvent(threading.Event):
        def set(self) -> None:
            super().set()
            stopped.set()

    # Only pages' own Event is swapped; patching the threading module would let any
    # other Event in the process fire the signal early.
    monkeypatch.setattr(
        pages, "threading", SimpleNamespace(Event=SignallingEvent, Lock=threading.Lock)
    )
    cdn = FakeCdn()
    cdn.broken[f"/galleries/{MEDIA}/2.jpg"] = 404

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/1.jpg"):
            # Page 1's first try fails only after page 2's 404 has stopped the gallery.
            assert stopped.wait(timeout=5)
            cdn.requests.append(request)
            return httpx.Response(500)
        return cdn(request)

    with make_images(handler, workers=2) as images:
        with pytest.raises(LibraryError, match="gallery 300000: 2 of 2 pages missing"):
            run(images, tmp_path, ["jpg", "jpg"], clock=clock, workers=2)
    assert sum(r.url.path.endswith("/1.jpg") for r in cdn.requests) == 1
    assert sum(r.url.path.endswith("/2.jpg") for r in cdn.requests) == 1
    assert list(tmp_path.iterdir()) == []


def test_a_404_stops_that_page_at_once_and_blames_stale_page_data(
    make_images: ImagesFactory, clock: FakeClock, tmp_path: Path
) -> None:
    cdn = FakeCdn()
    cdn.broken[f"/galleries/{MEDIA}/3.jpg"] = 404
    # One worker and the 404 on the last page: no other page is cut short by the stop.
    with make_images(cdn) as images:
        with pytest.raises(LibraryError, match="1 of 3 pages missing") as caught:
            run(images, tmp_path, ["jpg", "jpg", "jpg"], clock=clock, workers=1)
    assert "300000-00003.jpg is not on the image servers (HTTP 404)" in str(caught.value)
    assert "page data in the database may be stale" in str(caught.value)
    assert sum(url.endswith("/3.jpg") for url in cdn.urls) == 1
    assert clock.sleeps == []
    # The good pages stay for the next run; nothing half-written does.
    assert sorted(p.name for p in tmp_path.iterdir()) == ["300000-00001.jpg", "300000-00002.jpg"]


def test_every_missing_page_is_logged_and_counted_after_all_pages_had_their_tries(
    make_images: ImagesFactory,
    clock: FakeClock,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    cdn = FakeCdn()
    for number in (1, 3):
        cdn.broken[f"/galleries/{MEDIA}/{number}.jpg"] = 500
    with make_images(cdn) as images:
        with pytest.raises(LibraryError, match="gallery 300000: 2 of 4 pages missing"):
            run(images, tmp_path, ["jpg"] * 4, clock=clock, workers=1)
    failed = [r for r in caplog.records if r.getMessage().startswith("page failed")]
    assert [r.levelno for r in failed] == [logging.ERROR, logging.ERROR]
    assert all("id=300000 error_type=LibraryError" in r.getMessage() for r in failed)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["300000-00002.jpg", "300000-00004.jpg"]


def test_the_first_404_stops_the_gallery_before_any_other_page_is_requested(
    make_images: ImagesFactory,
    clock: FakeClock,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    cdn = FakeCdn()
    cdn.broken[f"/galleries/{MEDIA}/2.jpg"] = 404
    with make_images(cdn) as images:
        with pytest.raises(LibraryError, match="gallery 300000: 3 of 4 pages missing") as caught:
            run(images, tmp_path, ["jpg"] * 4, clock=clock, workers=1)
    assert "300000-00002.jpg is not on the image servers (HTTP 404)" in str(caught.value)
    assert [r.url.path for r in cdn.requests] == [f"/galleries/{MEDIA}/{n}.jpg" for n in (1, 2)]
    failed = [r for r in caplog.records if r.getMessage().startswith("page failed")]
    assert [r.getMessage().split(" error=")[0] for r in failed] == [
        "page failed id=300000 error_type=PageGoneError"
    ]
    assert any("stopped=2" in r.getMessage() for r in caplog.records)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["300000-00001.jpg"]


@pytest.fixture
def stopped(monkeypatch: pytest.MonkeyPatch) -> threading.Event:
    """Set when a gallery's stop flag is set; only pages' own Event class is swapped."""
    signal = threading.Event()

    class SignallingEvent(threading.Event):
        def set(self) -> None:
            super().set()
            signal.set()

    monkeypatch.setattr(
        pages, "threading", SimpleNamespace(Event=SignallingEvent, Lock=threading.Lock)
    )
    return signal


@pytest.fixture
def started_pages(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Count the pages a worker starts, holding the 4th start once for 0.3 s.

    A freed worker drains a queue of stopped pages faster than the main thread can cancel
    it; holding that worker once gives the cancel a fair chance to land first.
    """
    started: list[int] = []
    lock = threading.Lock()
    real = pages._fetch_page

    def counting(*args: Any) -> bool:
        with lock:
            started.append(1)
            hold = len(started) == 4
        if hold:
            time.sleep(0.3)
        return real(*args)

    monkeypatch.setattr(pages, "_fetch_page", counting)
    return started


def number(request: httpx.Request) -> int:
    return int(request.url.path.rsplit("/", 1)[1].split(".")[0])


def test_a_404_cancels_the_queued_pages_and_lets_the_pages_in_flight_finish(
    make_images: ImagesFactory,
    clock: FakeClock,
    tmp_path: Path,
    stopped: threading.Event,
    started_pages: list[int],
) -> None:
    in_flight = threading.Barrier(3, timeout=5)
    cdn = FakeCdn()
    cdn.broken[f"/galleries/{MEDIA}/1.jpg"] = 404

    def handler(request: httpx.Request) -> httpx.Response:
        if number(request) <= 3:
            in_flight.wait()
        if number(request) in (2, 3):
            # Still downloading when the 404 lands; they answer only once the gallery stopped.
            assert stopped.wait(timeout=2)
            time.sleep(0.2)
        return cdn(request)

    with make_images(handler, workers=3) as images:
        with pytest.raises(LibraryError, match="gallery 300000: 18 of 20 pages missing") as caught:
            download_pages(
                images,
                gallery_id=300000,
                media_id=MEDIA,
                page_exts=["jpg"] * 20,
                work=tmp_path,
                cdn_servers=CDN,
                circumvent_load_balancer=False,
                workers=3,
                pause=Pause(clock.sleep, clock),
            )
    assert "first: page 300000-00001.jpg is not on the image servers" in str(caught.value)
    assert sorted(number(r) for r in cdn.requests) == [1, 2, 3]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["300000-00002.jpg", "300000-00003.jpg"]
    # The three pages in flight and the one queued page a freed worker took before the
    # cancel; without stopping the queue all 20 start (and return on the flag, unrequested).
    assert 3 <= len(started_pages) <= 4


def test_a_page_that_starts_after_the_stop_makes_no_request(
    make_images: ImagesFactory, clock: FakeClock, tmp_path: Path
) -> None:
    cdn = FakeCdn()
    gone = threading.Event()
    with make_images(cdn) as images:
        args = (images, CDN, f"/galleries/{MEDIA}/1.jpg", tmp_path / "300000-00001.jpg", "jpg")
        assert pages._fetch_page(*args, Pause(clock.sleep, clock), gone) is True
        (tmp_path / "300000-00001.jpg").unlink()
        gone.set()
        assert pages._fetch_page(*args, Pause(clock.sleep, clock), gone) is False
    assert len(cdn.requests) == 1
    assert list(tmp_path.iterdir()) == []


def test_with_a_5xx_page_and_a_404_page_the_404_is_named_and_every_page_counted(
    make_images: ImagesFactory, clock: FakeClock, tmp_path: Path
) -> None:
    cdn = FakeCdn()
    cdn.broken[f"/galleries/{MEDIA}/1.jpg"] = 500
    cdn.broken[f"/galleries/{MEDIA}/2.jpg"] = 404
    with make_images(cdn) as images:
        with pytest.raises(LibraryError, match="gallery 300000: 4 of 4 pages missing") as caught:
            run(images, tmp_path, ["jpg"] * 4, clock=clock, workers=1)
    assert "first: page 300000-00002.jpg is not on the image servers (HTTP 404)" in str(
        caught.value
    )
    assert sorted(number(r) for r in cdn.requests) == [1, 1, 1, 2]
    assert list(tmp_path.iterdir()) == []


def test_a_page_paused_by_a_429_stops_without_sitting_out_the_pause_or_a_request(
    make_images: ImagesFactory, clock: FakeClock, tmp_path: Path, stopped: threading.Event
) -> None:
    both = threading.Barrier(2, timeout=5)
    cdn = FakeCdn()
    cdn.broken[f"/galleries/{MEDIA}/2.jpg"] = 404

    def handler(request: httpx.Request) -> httpx.Response:
        both.wait()
        if number(request) == 1:
            assert stopped.wait(timeout=2)
            cdn.requests.append(request)
            return httpx.Response(429, headers={"Retry-After": "30"})
        return cdn(request)

    with make_images(handler, workers=2) as images:
        with pytest.raises(LibraryError, match="gallery 300000: 2 of 2 pages missing"):
            run(images, tmp_path, ["jpg", "jpg"], clock=clock, workers=2)
    # The stop is checked before the pause: page 1 neither waits its 30 s nor asks again.
    assert clock.sleeps == []
    assert sorted(number(r) for r in cdn.requests) == [1, 2]
    assert list(tmp_path.iterdir()) == []


def test_a_stop_that_lands_during_the_pause_still_prevents_the_request(
    make_images: ImagesFactory, clock: FakeClock, tmp_path: Path
) -> None:
    gone = threading.Event()

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        gone.set()

    pause = Pause(sleep, clock)
    pause.extend(10, "other.jpg")
    cdn = FakeCdn()
    with make_images(cdn) as images:
        assert (
            pages._fetch_page(
                images,
                CDN,
                f"/galleries/{MEDIA}/1.jpg",
                tmp_path / "300000-00001.jpg",
                "jpg",
                pause,
                gone,
            )
            is False
        )
    assert clock.sleeps == [10.0]
    assert cdn.requests == []
    assert list(tmp_path.iterdir()) == []
