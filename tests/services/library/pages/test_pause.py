# Standard library
import threading
from pathlib import Path

# Third party
import httpx
import pytest

# Internal
from app.services.library import LibraryError
from app.services.library.pages import Pause, download_pages
from tests.conftest import FakeCdn, FakeClock, ImagesFactory
from tests.services.library.pages.conftest import CDN, MEDIA, page_url, run


class StillClock:
    """A clock that never moves; sleeps are only recorded, from any thread."""

    def __init__(self) -> None:
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return 1000.0

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        if len(self.sleeps) > 10:
            raise AssertionError("a wait that never ends")


def test_a_pause_waits_until_its_time_and_logs_only_when_a_new_one_starts(
    clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    pause = Pause(clock.sleep, clock)
    pause.wait()
    assert clock.sleeps == []
    pause.extend(20, "a.jpg")
    pause.extend(5, "b.jpg")
    pause.wait()
    assert clock.sleeps == [20.0]
    pause.wait()
    assert clock.sleeps == [20.0]
    pause.extend(7, "c.jpg")
    pause.wait()
    assert clock.sleeps == [20.0, 7.0]
    assert [r.getMessage() for r in caplog.records] == [
        "image servers asked to slow down, all page downloads wait wait=20s page=a.jpg",
        "image servers asked to slow down, all page downloads wait wait=7s page=c.jpg",
    ]


def test_one_429_makes_the_other_workers_wait_and_three_tries_still_hold(
    make_images: ImagesFactory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    still = StillClock()
    first_tries = threading.Barrier(2, timeout=5)
    both_paused = threading.Barrier(2, timeout=5)
    seen: list[str] = []
    real_extend = Pause.extend

    def extend(self: Pause, seconds: float, page: str) -> None:
        real_extend(self, seconds, page)
        if len(seen) <= 2:
            both_paused.wait()

    monkeypatch.setattr(Pause, "extend", extend)

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if len(seen) <= 2:
            first_tries.wait()
        return httpx.Response(429, headers={"Retry-After": "20"})

    with make_images(handler, workers=2) as images:
        with pytest.raises(LibraryError, match="2 of 2 pages missing"):
            download_pages(
                images,
                gallery_id=300000,
                media_id=MEDIA,
                page_exts=["jpg", "jpg"],
                work=tmp_path,
                cdn_servers=CDN,
                circumvent_load_balancer=False,
                workers=2,
                pause=Pause(still.sleep, still),
            )
    assert sorted(url.rsplit("/", 1)[1] for url in seen) == ["1.jpg"] * 3 + ["2.jpg"] * 3
    # Both pages waited the shared 20 s before each later try, not only the page that got it.
    assert still.sleeps == [20.0] * 4
    pauses = [r for r in caplog.records if "asked to slow down" in r.getMessage()]
    assert len(pauses) == 1
    assert "wait=20s" in pauses[0].getMessage()


def test_one_pause_carries_its_wait_into_the_next_gallery(
    make_images: ImagesFactory, clock: FakeClock, tmp_path: Path
) -> None:
    cdn = FakeCdn()
    for server in ("https://i.nhentai.net", *CDN[:2]):
        cdn.script(page_url(server, 1), httpx.Response(503, headers={"Retry-After": "30"}))
    for gallery in ("a", "b"):
        (tmp_path / gallery).mkdir()
    pause = Pause(clock.sleep, clock)
    with make_images(cdn) as images:
        with pytest.raises(LibraryError):
            run(images, tmp_path / "a", ["jpg"], clock=clock, pause=pause)
        assert clock.sleeps == [30.0, 30.0]
        run(images, tmp_path / "b", ["jpg"], clock=clock, pause=pause)
    assert clock.sleeps == [30.0, 30.0, 30.0]


def test_a_wait_sleeps_again_when_the_pause_moves_later_during_the_sleep(clock: FakeClock) -> None:
    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        if len(clock.sleeps) == 1:
            pause.extend(5, "late.jpg")

    pause = Pause(sleep, clock)
    pause.extend(10, "first.jpg")
    pause.wait()
    assert clock.sleeps == [10.0, 5.0]


def test_a_wait_does_not_sleep_again_for_an_extend_that_ends_sooner(clock: FakeClock) -> None:
    def sleep(seconds: float) -> None:
        pause.extend(3, "short.jpg")
        clock.sleep(seconds)

    pause = Pause(sleep, clock)
    pause.extend(10, "first.jpg")
    pause.wait()
    assert clock.sleeps == [10.0]


def test_a_wait_picks_up_an_extend_from_another_worker(clock: FakeClock) -> None:
    sleeping, extended = threading.Event(), threading.Event()

    def sleep(seconds: float) -> None:
        sleeping.set()
        assert extended.wait(5)
        clock.sleep(seconds)

    pause = Pause(sleep, clock)

    def other_worker() -> None:
        assert sleeping.wait(5)
        pause.extend(30, "other.jpg")
        extended.set()

    worker = threading.Thread(target=other_worker)
    worker.start()
    pause.extend(10, "first.jpg")
    pause.wait()
    worker.join(5)
    assert clock.sleeps == [10.0, 20.0]


def test_a_clock_that_does_not_move_still_sleeps_once() -> None:
    still = StillClock()
    pause = Pause(still.sleep, still)
    pause.extend(20, "a.jpg")
    pause.wait()
    assert still.sleeps == [20.0]
