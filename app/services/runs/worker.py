"""The server's one run worker: a thread that takes queued runs from app_run, oldest first.

The queue is the table itself, so a run queued before a restart is still there after it. A
cancel or a shutdown sets the stop event the running run checks before each page and gallery.
How a stopped run is recorded:

- cancelled by the user: cancelled
- stopped by a shutdown after a gallery began: interrupted, resumable as a new run
- stopped by a shutdown before any gallery began: back to queued, run again after a restart
- still going when the shutdown wait ends: left running, marked interrupted at the next start
"""

# Standard library
import logging
import threading
from collections import Counter
from collections.abc import Callable
from contextlib import nullcontext

# Third party
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

# Internal
from app.core.config import ConfigError
from app.core.logging import log_failure, run_logging
from app.services.library.pages import Pause
from app.services.nhentai.client import ImageClient, NhentaiClient
from app.services.runs import store
from app.services.runs.execute import (
    RunOutcome,
    RunResult,
    Tools,
    crashed,
    execute,
    log_run_done,
    log_run_start,
)
from app.services.settings import SettingsService

log = logging.getLogger(__name__)

IDLE_POLL_SECONDS = 5.0
FAILURE_BACKOFF_SECONDS = 30.0


class Worker:
    """Runs one queued run at a time on its own thread."""

    def __init__(
        self,
        engine: Engine,
        settings: SettingsService,
        client: Callable[[], NhentaiClient],
        images: ImageClient,
        pause: Pause,
        after_run: Callable[[], None],
    ) -> None:
        self._engine = engine
        self._settings = settings
        self._client = client
        self._tools = Tools(image_client=lambda _workers: nullcontext(images))
        self._pause = pause
        self._after_run = after_run
        self._wake = threading.Event()
        # Two signals: the run stops on _halt either way, _shutdown says it was not the user.
        self._shutdown = threading.Event()
        self._halt = threading.Event()
        self._lock = threading.Lock()
        self._current: int | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="run-worker", daemon=True)
        self._thread.start()

    def wake(self) -> None:
        self._wake.set()

    def cancel(self, run_id: int) -> bool:
        """Ask the running run to stop; False when run_id is not the one running."""
        with self._lock:
            if self._current != run_id:
                return False
            self._halt.set()
        log.info("run cancel requested run_id=%d", run_id)
        return True

    def stop(self, timeout: float) -> None:
        """Take no new run and stop the current one before its next page or gallery.

        A run still going at timeout stays running and is recovered at the next start.
        """
        with self._lock:
            self._shutdown.set()
            self._halt.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout)
            if self._thread.is_alive():
                log.warning("run worker still busy at shutdown timeout=%.0fs", timeout)

    def _loop(self) -> None:
        log.info("run worker start")
        while not self._shutdown.is_set():
            try:
                ran = self.run_next()
            except Exception:
                log.exception("run worker step failed, retrying later")
                self._shutdown.wait(FAILURE_BACKOFF_SECONDS)
                continue
            if not ran:
                self._wake.wait(IDLE_POLL_SECONDS)
                self._wake.clear()
        log.info("run worker stop")

    def run_next(self) -> bool:
        """Run the oldest queued run to its end; False when none is queued or shutting down."""
        if self._shutdown.is_set():
            return False
        claimed = store.claim_next(self._engine)
        if claimed is None:
            return False
        run_id, kind, source_json, options_json = claimed
        with self._lock:
            self._current = run_id
            if not self._shutdown.is_set():
                self._halt.clear()
        try:
            with run_logging(run_id, self._settings.current.log_path):
                self._run(run_id, kind, source_json, options_json)
        except Exception as error:
            message = crashed(kind, error)
            try:
                store.finish_run(
                    self._engine, run_id, RunOutcome.CRASHED.status, Counter(), message
                )
            except SQLAlchemyError as failure:
                log_failure(log, "run record not updated", failure, run_id=run_id)
            log_run_done(kind, RunResult(outcome=RunOutcome.CRASHED, error=message))
        finally:
            with self._lock:
                self._current = None
        self._after_run()
        return True

    def _run(self, run_id: int, kind: str, source_json: str, options_json: str) -> None:
        log_run_start(kind)
        try:
            spec = store.spec_from_row(kind, source_json, options_json)
            settings = spec.settings(self._settings.current)
        except ConfigError as error:
            log_failure(log, "run refused", error, run_id=run_id)
            store.finish_run(
                self._engine, run_id, RunOutcome.SETUP_FAILED.status, Counter(), str(error)
            )
            log_run_done(kind, RunResult(outcome=RunOutcome.SETUP_FAILED, error=str(error)))
            return
        result = execute(
            spec,
            settings,
            engine=self._engine,
            client=self._client(),
            run_id=run_id,
            pause=self._pause,
            stop=self._halt,
            shutdown=self._shutdown,
            tools=self._tools,
            announce=False,
        )
        if result.outcome is RunOutcome.INTERRUPTED:
            try:
                store.requeue_unstarted(self._engine, run_id)
            except SQLAlchemyError as error:
                log_failure(log, "interrupted run not put back in the queue", error, run_id=run_id)
