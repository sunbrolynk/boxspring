"""Run one metadata or download pass: gather the ids, then fetch or archive each in turn.

The command line and the server both run through execute(), which writes the run's one start
line and one done line and never raises: every ending is a RunOutcome with its exit code.
"""

# Standard library
import enum
import logging
import threading
import time
from collections import Counter
from collections.abc import Callable
from contextlib import AbstractContextManager, ExitStack
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path

# Third party
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

# Internal
from app.core.cancel import RunCancelledError, raise_if_stopped
from app.core.config import Settings
from app.core.logging import SLOW_GALLERY_SECONDS, log_failure
from app.services.library import LibraryError
from app.services.library.archive import Outcome, archive_gallery
from app.services.library.pages import Pause
from app.services.library.paths import warn_rust_files_beside
from app.services.nhentai.client import (
    ApiKeyError,
    BlockedError,
    ImageClient,
    NhentaiClient,
    NhentaiError,
    RateLimitedError,
)
from app.services.nhentai.gallery import StoreError, fetch_gallery
from app.services.nhentai.search import search_ids
from app.services.nhentai.validation import parse_gallery_id
from app.services.runs import store
from app.services.runs.spec import RunSpec

log = logging.getLogger(__name__)

# These fail every later request the same way, so the run stops instead of spending calls.
RUN_STOPPING_ERRORS = (ApiKeyError, BlockedError, RateLimitedError)
_run_started: ContextVar[float | None] = ContextVar("run_started", default=None)


class RunOutcome(enum.Enum):
    """How a run ended: the word in its done line, its app_run status and its exit code."""

    FINISHED = ("finished", "succeeded", 0)
    FAILED = ("failed", "failed", 1)
    SETUP_FAILED = ("failed", "failed", 2)
    CRASHED = ("crashed", "failed", 3)
    # 128 + SIGINT, what a shell reports for a command stopped with Ctrl+C.
    CANCELLED = ("cancelled", "cancelled", 130)
    # The process is shutting down: the run is not the user's choice to stop, and resumable.
    INTERRUPTED = ("interrupted", "interrupted", 130)

    @property
    def word(self) -> str:
        return self.value[0]

    @property
    def status(self) -> str:
        return self.value[1]

    @property
    def exit_code(self) -> int:
        return self.value[2]


@dataclass
class RunResult:
    """What a run did; completed is False when it ended before or during the gallery loop."""

    outcome: RunOutcome = RunOutcome.FINISHED
    counts: Counter[str] = field(default_factory=Counter)
    ids: list[int] = field(default_factory=list)
    truncated: bool = False
    completed: bool = False
    error: str | None = None


def read_ids(path: Path) -> list[int]:
    """Gallery ids from a file with one per line; other lines are skipped and only counted."""
    ids: list[int] = []
    skipped = 0
    # utf-8-sig: a BOM from Windows Notepad would otherwise hide the first id.
    for line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        if not line.strip():
            continue
        gallery_id = parse_gallery_id(line.strip())
        if gallery_id is None:
            skipped += 1
        else:
            ids.append(gallery_id)
    log.info("id file read path=%s ids=%d skipped_lines=%d", path, len(ids), skipped)
    return ids


def gather_ids(
    spec: RunSpec,
    settings: Settings,
    client: NhentaiClient,
    stop: threading.Event | None = None,
) -> tuple[list[int], bool]:
    """The ids to fetch, in order, without duplicates or blacklisted ids.

    The flag says whether the search was cut off at MAX_SEARCH_PAGES.
    """
    truncated = False
    if spec.ids is not None:
        ids = list(spec.ids)
    elif spec.id_file is not None:
        ids = read_ids(spec.id_file)
    else:
        ids, truncated = search_ids(client, list(spec.tags or ()), stop)
    blacklist_path = settings.dontdownloadme_filepath
    blacklist = set(read_ids(blacklist_path)) if blacklist_path.is_file() else set()
    kept = [gallery_id for gallery_id in dict.fromkeys(ids) if gallery_id not in blacklist]
    if len(kept) < len(set(ids)):
        log.info("blacklist applied removed=%d", len(set(ids)) - len(kept))
    return kept, truncated


@dataclass(frozen=True)
class Tools:
    """The functions a run calls per gallery; the command line passes its own for its tests."""

    fetch: Callable[..., bool] = fetch_gallery
    archive: Callable[..., Outcome] = archive_gallery
    # Entered for the run: the command line opens a client per run, the server lends its own.
    image_client: Callable[[int], AbstractContextManager[ImageClient]] = ImageClient


def _processor(
    kind: str,
    settings: Settings,
    client: NhentaiClient,
    engine: Engine,
    stack: ExitStack,
    pause: Pause | None,
    stop: threading.Event | None,
    tools: Tools,
) -> Callable[[int], str]:
    """One gallery per call, returning saved, skipped or not found."""
    if kind == "metadata":
        return lambda gallery_id: (
            "saved" if tools.fetch(client, engine, gallery_id) else "not found"
        )
    cdn_servers = client.image_servers()
    images = stack.enter_context(tools.image_client(settings.download_workers))
    shared_pause = pause or Pause()
    warn_rust_files_beside(settings.library_path)

    def download(gallery_id: int) -> str:
        return tools.archive(
            gallery_id,
            client=client,
            images=images,
            cdn_servers=cdn_servers,
            engine=engine,
            settings=settings,
            pause=shared_pause,
            stop=stop,
        ).value

    return download


def _stopped(kind: str, error: BaseException, detail: str = "") -> None:
    log_failure(log, f"{kind} run stopped", error, suffix=detail)


def _loop(
    spec: RunSpec,
    settings: Settings,
    client: NhentaiClient,
    engine: Engine,
    result: RunResult,
    run_id: int | None,
    pause: Pause | None,
    stop: threading.Event | None,
    tools: Tools,
) -> None:
    kind = spec.kind
    with ExitStack() as stack:
        try:
            result.ids, result.truncated = gather_ids(spec, settings, client, stop)
            if run_id is not None:
                store.add_items(engine, run_id, result.ids, result.truncated)
            # A download with nothing to fetch asks for no image servers.
            mode = "download" if kind == "download" and result.ids else "metadata"
            process = _processor(mode, settings, client, engine, stack, pause, stop, tools)
        except OSError as error:
            _stopped(kind, error, f" file={error.filename}")
            result.outcome, result.error = RunOutcome.SETUP_FAILED, str(error)
            return
        except NhentaiError as error:
            _stopped(kind, error)
            result.outcome, result.error = RunOutcome.FAILED, str(error)
            return
        for position, gallery_id in enumerate(result.ids):
            raise_if_stopped(stop, "stop requested; the remaining galleries were not tried")
            _item(engine, run_id, gallery_id, "started")
            started = time.monotonic()
            try:
                outcome = process(gallery_id)
            except RUN_STOPPING_ERRORS as error:
                untried = len(result.ids) - position
                result.counts["failed"] += untried
                _item(engine, run_id, gallery_id, "failed", str(error))
                _stopped(kind, error, f"; {untried} galleries not fetched")
                result.error = str(error)
                break
            except (NhentaiError, StoreError, LibraryError) as error:
                result.counts["failed"] += 1
                _item(engine, run_id, gallery_id, "failed", str(error))
            except BaseException as error:
                stopped = isinstance(error, KeyboardInterrupt | RunCancelledError)
                _item(engine, run_id, gallery_id, "interrupted" if stopped else "failed")
                raise
            else:
                result.counts[outcome] += 1
                _item(engine, run_id, gallery_id, store.ITEM_STATUS[outcome])
            finally:
                seconds = time.monotonic() - started
                if seconds > SLOW_GALLERY_SECONDS:
                    log.warning("gallery slow id=%d duration_ms=%d", gallery_id, seconds * 1000)
    result.completed = True
    if result.counts["failed"] or result.truncated:
        result.outcome = RunOutcome.FAILED


def _item(
    engine: Engine, run_id: int | None, gallery_id: int, status: str, error: str | None = None
) -> None:
    if run_id is not None:
        store.set_item(engine, run_id, gallery_id, status, error)


def execute(
    spec: RunSpec,
    settings: Settings,
    *,
    engine: Engine,
    client: NhentaiClient,
    run_id: int | None = None,
    pause: Pause | None = None,
    stop: threading.Event | None = None,
    shutting_down: Callable[[], bool] | None = None,
    tools: Tools | None = None,
    announce: bool = True,
) -> RunResult:
    """Run spec with settings, already the run's snapshot, and return how it went.

    With run_id the run's row and its galleries are kept up to date in app_run. pause is
    shared by every download of the process when given, else one is made for this run.
    stop, when set, ends the run before its next page or gallery: cancelled, or interrupted
    when shutting_down() says the process, not the user, stopped it. announce=False is for a
    caller that already logged the start.
    """
    kind = spec.kind
    result = RunResult()
    if announce:
        log_run_start(kind)
    try:
        if run_id is not None:
            store.begin_run(engine, run_id, spec, settings)
        _loop(spec, settings, client, engine, result, run_id, pause, stop, tools or Tools())
    except (KeyboardInterrupt, RunCancelledError) as error:
        _stopped(kind, error)
        closing = shutting_down is not None and shutting_down()
        result.outcome = RunOutcome.INTERRUPTED if closing else RunOutcome.CANCELLED
        result.error = str(error)
    except Exception as error:
        result.outcome, result.error = RunOutcome.CRASHED, crashed(kind, error)
    end_run(kind, result, engine=engine, run_id=run_id)
    return result


def end_run(
    kind: str, result: RunResult, *, engine: Engine | None = None, run_id: int | None = None
) -> None:
    """Record how the run ended when it has a row, then log its one end line."""
    if engine is not None and run_id is not None:
        try:
            store.finish_run(engine, run_id, result.outcome.status, result.counts, result.error)
        except SQLAlchemyError as error:
            log_failure(log, "run record not updated", error, run_id=run_id)
    log_run_done(kind, result)


def log_run_start(kind: str) -> None:
    _run_started.set(time.monotonic())
    log.info("%s run start", kind)


def log_run_done(kind: str, result: RunResult) -> None:
    """The run's one end line, whichever way it ended; the duration runs from its start line."""
    started = _run_started.get()
    log.info(
        "%s run done ids=%d truncated=%s"
        + "".join(f" {name}=%d" for name in store.COUNTED)
        + " duration_ms=%d outcome=%s",
        kind,
        len(result.ids),
        result.truncated,
        *(result.counts[word] for word in (*store.ITEM_STATUS, "failed")),
        0 if started is None else (time.monotonic() - started) * 1000,
        result.outcome.word,
    )


def crashed(kind: str, error: BaseException) -> str:
    """Log an unexpected error with its traceback; returns the text the run record keeps."""
    log.exception("%s run stopped unexpectedly error_type=%s", kind, type(error).__name__)
    return f"unexpected {type(error).__name__}; the log holds the traceback"
