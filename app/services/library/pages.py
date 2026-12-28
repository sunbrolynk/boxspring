"""Download a gallery's pages into its work folder, in parallel, with bounded tries.

Only ImageClient.download runs in the worker threads; API calls stay on the caller's thread.
Each page runs in a copy of the caller's context, so its log lines belong to the caller's run.
"""

# Standard library
import contextvars
import logging
import random
import threading
import time
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from itertools import cycle, islice
from pathlib import Path

# Internal
from app.core.cancel import RunCancelledError
from app.core.files import regular_or_absent
from app.core.logging import log_failure
from app.services.library import LibraryError
from app.services.nhentai.client import (
    DEFAULT_IMAGE_SERVER,
    HEADER_BYTES,
    MAX_IMAGE_BYTES,
    ImageClient,
    ImageError,
    ImageNotFoundError,
)

log = logging.getLogger(__name__)

TRIES_PER_PAGE = 3
STOP_POLL_SECONDS = 0.5
PNG_END = b"\x00\x00\x00\x00IEND\xaeB`\x82"


def header_ok(ext: str) -> Callable[[bytes], bool]:
    """A check that a file's first bytes are the image type its extension names."""
    if ext == "jpg":
        return lambda head: head.startswith(b"\xff\xd8\xff")
    if ext == "png":
        return lambda head: head.startswith(b"\x89PNG\r\n\x1a\n")
    if ext == "gif":
        return lambda head: head.startswith((b"GIF87a", b"GIF89a"))
    if ext == "webp":
        return lambda head: head.startswith(b"RIFF") and head[8:12] == b"WEBP"
    raise ValueError(f"unknown image extension {ext!r}")


def page_name(gallery_id: int, number: int, ext: str) -> str:
    """`{id}-{00001}.{ext}`, the name inside the cbz and in the work folder."""
    return f"{gallery_id}-{number:05d}.{ext}"


def _ends_whole(ext: str, head: bytes, tail: bytes, size: int) -> bool:
    """The format's own end marker: a cut-off file fails even with a good header."""
    if ext == "jpg":
        return tail.endswith(b"\xff\xd9")
    if ext == "png":
        return tail.endswith(PNG_END)
    if ext == "gif":
        return tail.endswith(b"\x3b")
    return int.from_bytes(head[4:8], "little") + 8 == size


def _reusable(path: Path, ext: str) -> bool:
    """True for a leftover page that is whole; anything else is removed and fetched again.

    A JPEG with trailing bytes counts as cut off, which costs one extra request.
    """
    if not regular_or_absent(path):
        return False
    size = path.stat().st_size
    if 0 < size <= MAX_IMAGE_BYTES:
        with path.open("rb") as file:
            head = file.read(HEADER_BYTES)
            file.seek(max(size - len(PNG_END), 0))
            tail = file.read()
        if header_ok(ext)(head) and _ends_whole(ext, head, tail, size):
            return True
    log.warning("leftover page is incomplete, fetching it again path=%s size=%d", path, size)
    path.unlink()
    return False


def _server_order(cdn_servers: list[str], circumvent_load_balancer: bool) -> list[str]:
    # A fresh order per page spreads the fallback load, as Rust did.
    servers = random.sample(cdn_servers, len(cdn_servers))
    return servers if circumvent_load_balancer else [DEFAULT_IMAGE_SERVER, *servers]


class Pause:
    """A not-before time shared by every page download: one 429 or 5xx slows them all.

    The server has one per process, owned by its Runtime and lent to every run, so neither the
    next gallery nor the next run starts at full speed after a 429. The command line makes
    one per run.
    """

    def __init__(
        self,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._sleep = sleep
        self._clock = clock
        self._lock = threading.Lock()
        self._until = 0.0

    def extend(self, seconds: float, page: str) -> None:
        if seconds <= 0:
            return
        with self._lock:
            now = self._clock()
            if now >= self._until:
                log.warning(
                    "image servers asked to slow down, all page downloads wait wait=%.0fs page=%s",
                    seconds,
                    page,
                )
            self._until = max(self._until, now + seconds)

    def wait(self) -> None:
        """Sleep until the not-before time, again if another worker moved it during the sleep."""
        while True:
            with self._lock:
                target = self._until
                remaining = target - self._clock()
            if remaining <= 0:
                return
            self._sleep(remaining)
            with self._lock:
                if self._until <= target:
                    return


class PageGoneError(LibraryError):
    """A page answered 404; the gallery's other page URLs are stale the same way."""


def _fetch_page(
    images: ImageClient,
    servers: list[str],
    url_path: str,
    dest: Path,
    ext: str,
    pause: Pause,
    gone: threading.Event,
) -> bool:
    """Up to TRIES_PER_PAGE tries across servers; False when the gallery was stopped first.

    A 404 ends the page at once, being gone everywhere, and sets gone; every page checks
    gone before each try, so after it no page of the gallery makes another request:
    nhentai bans clients that keep requesting invalid page URLs.
    """
    error: ImageError | None = None
    for server in islice(cycle(servers), TRIES_PER_PAGE):
        # Checked on both sides of the wait: a stopped page never sits out a pause, and a
        # stop that lands during the pause still prevents the request.
        if gone.is_set():
            return False
        pause.wait()
        if gone.is_set():
            return False
        try:
            images.download(server, url_path, dest, header_ok(ext))
            return True
        except ImageNotFoundError:
            gone.set()
            raise PageGoneError(
                f"page {dest.name} is not on the image servers (HTTP 404); the gallery's page "
                "data in the database may be stale, fetch its metadata again"
            ) from None
        except ImageError as failure:
            error = failure
            log_failure(log, "page try failed", failure, level=logging.WARNING, page=dest.name)
            if failure.retry_after is not None:
                pause.extend(failure.retry_after, dest.name)
    raise LibraryError(f"page {dest.name} failed {TRIES_PER_PAGE} tries, last: {error}") from error


def download_pages(
    images: ImageClient,
    *,
    gallery_id: int,
    media_id: int,
    page_exts: list[str],
    work: Path,
    cdn_servers: list[str],
    circumvent_load_balancer: bool,
    workers: int,
    pause: Pause,
    stop: threading.Event | None = None,
) -> list[str]:
    """Every page in work under its page name, reusing good leftovers; returns the names.

    Raises LibraryError when any page is still missing, after every page had its tries, or
    at the first 404, after which no page makes another request; downloads already under
    way finish. When stop is set, pages stop the same way and RunCancelledError is raised
    once the downloads under way finish; pages already written stay for the next run. Any
    other error from a worker, a programming error, comes out unchanged.
    """
    if stop is not None and stop.is_set():
        raise RunCancelledError(f"gallery {gallery_id}: stopped before its pages")
    names = [page_name(gallery_id, n, ext) for n, ext in enumerate(page_exts, 1)]
    missing = [
        (n, ext) for n, ext in enumerate(page_exts, 1) if not _reusable(work / names[n - 1], ext)
    ]
    log.info(
        "pages download start id=%d pages=%d reused=%d",
        gallery_id,
        len(names),
        len(names) - len(missing),
    )
    gone = threading.Event()
    cancelled = False
    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="page")
    try:
        futures = [
            # One copy per page: a context cannot be entered by two threads at once.
            pool.submit(
                contextvars.copy_context().run,
                _fetch_page,
                images,
                _server_order(cdn_servers, circumvent_load_balancer),
                f"/galleries/{media_id}/{n}.{ext}",
                work / names[n - 1],
                ext,
                pause,
                gone,
            )
            for n, ext in missing
        ]
        pending = set(futures)
        while pending:
            if stop is not None and stop.is_set() and not gone.is_set():
                # The stop acts like a 404 for pages not yet requested.
                cancelled = True
                gone.set()
                break
            done, pending = wait(
                pending,
                timeout=None if stop is None else STOP_POLL_SECONDS,
                return_when=FIRST_COMPLETED,
            )
            if any(not f.cancelled() and isinstance(f.exception(), PageGoneError) for f in done):
                break
    finally:
        # After a 404, a stop or on Ctrl+C the queued pages are dropped; only the downloads
        # already running finish.
        pool.shutdown(wait=True, cancel_futures=True)
    ran = [future for future in futures if not future.cancelled()]
    failed = [error for error in (f.exception() for f in ran) if error is not None]
    for error in failed:
        if not isinstance(error, LibraryError | OSError):
            raise error
    for error in failed:
        log_failure(log, "page failed", error, id=gallery_id)
    fetched = sum(1 for f in ran if f.exception() is None and f.result())
    if cancelled:
        log.info(
            "pages stopped, the run was asked to stop id=%d fetched=%d stopped=%d",
            gallery_id,
            fetched,
            len(missing) - fetched - len(failed),
        )
        raise RunCancelledError(f"gallery {gallery_id}: stopped between pages")
    if gone.is_set():
        log.warning(
            "pages stopped after a 404, the page data is stale id=%d stopped=%d",
            gallery_id,
            len(missing) - fetched - len(failed),
        )
    if fetched < len(missing):
        first = next((e for e in failed if isinstance(e, PageGoneError)), failed[0])
        disk_error = next((error for error in failed if isinstance(error, OSError)), None)
        raise LibraryError(
            f"gallery {gallery_id}: {len(missing) - fetched} of {len(names)} pages missing; "
            f"first: {first}"
        ) from disk_error
    log.info("pages download done id=%d pages=%d fetched=%d", gallery_id, len(names), len(missing))
    return names
