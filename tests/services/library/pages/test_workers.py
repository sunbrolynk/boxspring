# Standard library
import errno
import os
import signal
import threading
import time
from pathlib import Path
from typing import Any

# Third party
import httpx
import pytest

# Internal
from app.services.library import LibraryError
from app.services.library.pages import page_name
from tests.conftest import FakeCdn, FakeClock, ImagesFactory
from tests.services.library.pages.conftest import run, served


@pytest.mark.parametrize("workers", [1, 3, 16])
def test_the_worker_count_does_not_change_the_result(
    make_images: ImagesFactory, clock: FakeClock, tmp_path: Path, workers: int
) -> None:
    exts = ["jpg", "png", "webp", "gif"] * 5
    with make_images(FakeCdn(), workers=workers) as images:
        names = run(images, tmp_path, exts, clock=clock, workers=workers)
    assert names == [page_name(300000, n, ext) for n, ext in enumerate(exts, 1)]
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == {
        names[n - 1]: served(n, ext) for n, ext in enumerate(exts, 1)
    }


@pytest.mark.parametrize(("workers", "parallel"), [(2, True), (1, False)])
def test_workers_download_pages_at_the_same_time(
    make_images: ImagesFactory, clock: FakeClock, tmp_path: Path, workers: int, parallel: bool
) -> None:
    # Each answer waits for a second request to be in flight: only parallel workers get past.
    barrier = threading.Barrier(2, timeout=0.5)
    cdn = FakeCdn()

    def handler(request: httpx.Request) -> Any:
        try:
            barrier.wait()
        except threading.BrokenBarrierError:
            raise httpx.ConnectTimeout("no second request in flight") from None
        return cdn(request)

    with make_images(handler, workers=workers) as images:
        if parallel:
            run(images, tmp_path, ["jpg", "jpg"], clock=clock, workers=workers)
        else:
            with pytest.raises(LibraryError):
                run(images, tmp_path, ["jpg", "jpg"], clock=clock, workers=workers)
    assert len(cdn.requests) == (2 if parallel else 0)


def test_a_disk_error_in_a_worker_fails_the_gallery_with_the_os_error_as_cause(
    make_images: ImagesFactory,
    clock: FakeClock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def disk_full(source: object, target: object) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr("app.services.nhentai.client.os.replace", disk_full)
    with make_images(FakeCdn()) as images:
        with pytest.raises(LibraryError, match="1 of 1 pages missing") as caught:
            run(images, tmp_path, ["jpg"], clock=clock)
    assert isinstance(caught.value.__cause__, OSError)
    assert caught.value.__cause__.errno == errno.ENOSPC
    assert list(tmp_path.iterdir()) == []


def test_a_server_that_fails_the_host_rule_is_a_wiring_error_not_a_missing_page(
    make_images: ImagesFactory, clock: FakeClock, tmp_path: Path
) -> None:
    cdn = FakeCdn()
    with make_images(cdn) as images:
        with pytest.raises(ValueError, match="not an image server URL"):
            run(
                images,
                tmp_path,
                ["jpg"],
                clock=clock,
                cdn=["http://i1.nhentai.net"],
                circumvent=True,
            )
    assert cdn.requests == []


def test_a_programming_error_in_a_worker_comes_out_unchanged(
    clock: FakeClock, tmp_path: Path
) -> None:
    class Broken:
        def download(self, *args: object) -> int:
            raise TypeError("wrong arguments")

    with pytest.raises(TypeError, match="wrong arguments"):
        run(Broken(), tmp_path, ["jpg"], clock=clock)  # type: ignore[arg-type]


def test_ctrl_c_drops_the_queued_pages_and_lets_the_running_one_finish(
    make_images: ImagesFactory, clock: FakeClock, tmp_path: Path
) -> None:
    started = threading.Event()
    cdn = FakeCdn()

    def slow(request: httpx.Request) -> httpx.Response:
        started.set()
        time.sleep(0.4)
        return cdn(request)

    def interrupt() -> None:
        started.wait(5)
        # Let the main thread finish queueing and block in its wait before Ctrl+C lands.
        time.sleep(0.1)
        os.kill(os.getpid(), signal.SIGINT)

    threading.Thread(target=interrupt, daemon=True).start()
    with make_images(slow, workers=1) as images:
        with pytest.raises(KeyboardInterrupt):
            run(images, tmp_path, ["jpg"] * 10, clock=clock, workers=1)
    assert len(cdn.requests) == 1
    assert [p.name for p in tmp_path.iterdir()] == ["300000-00001.jpg"]
