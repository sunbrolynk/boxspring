"""The server's one run worker: a thread that takes queued runs from app_run, oldest first.

The queue is the table itself, so a run queued before a restart is still there after it. A
cancel or a shutdown sets the stop event the running run checks before each page and gallery.
How a stopped run is recorded:

- cancelled by the user: cancelled, even when a shutdown follows
- stopped by a shutdown after a gallery began: interrupted, resumable as a new run
- stopped by a shutdown before any gallery began: back to queued, run again after a restart
- still going when the shutdown wait ends: left running, marked interrupted at the next start
"""

# Standard library
import logging
import threading
import time
from collections.abc import Callable
from contextlib import nullcontext

# Third party
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

# Internal
from app.core.config import ConfigError
from app.core.logging import Op, bound, current_run, log_failure, run_logging
from app.services.library.pages import Pause
from app.services.nhentai.client import ImageClient, NhentaiClient
from app.services.runs import store
from app.services.runs.execute import (
    RunOutcome,
    RunResult,
    Tools,
    crashed,
    end_run,
    execute,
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
        # Set by a user cancel of the current run, so a later shutdown cannot requeue it.
        self._user_cancelled = False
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
            self._user_cancelled = True
            self._halt.set()
        log.info("run cancel requested run_id=%d", run_id)
        return True

    @property
    def current(self) -> int | None:
        """The run being worked on, None between runs."""
        with self._lock:
            return self._current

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
        started = time.monotonic()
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
        log.info("run worker stop duration_ms=%d", (time.monotonic() - started) * 1000)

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
            self._user_cancelled = False
            # A stop that landed during the claim must still stop this run.
            if not self._shutdown.is_set():
                self._halt.clear()
        announced = False
        with bound(Op(f"{kind} run"), "worker"):
            try:
                with run_logging(run_id, self._settings.current.log_path):
                    log_run_start(kind)
                    announced = True
                    try:
                        self._run(run_id, kind, source_json, options_json)
                    except Exception as error:
                        # Inside the run's log context, so the traceback lands in its own file.
                        self._crashed(kind, run_id, error)
            except Exception as error:
                # The run's log file failed to open or close; tag the lines with the run by hand.
                token = current_run.set(run_id)
                try:
                    if announced:
                        log_failure(log, "run log not closed", error, run_id=run_id)
                    else:
                        log_run_start(kind)
                        self._crashed(kind, run_id, error)
                finally:
                    current_run.reset(token)
            finally:
                with self._lock:
                    self._current = None
        self._after_run()
        return True

    def _crashed(self, kind: str, run_id: int, error: BaseException) -> None:
        message = crashed(kind, error)
        end_run(
            kind,
            RunResult(outcome=RunOutcome.CRASHED, error=message),
            engine=self._engine,
            run_id=run_id,
        )

    def _stopped_by_shutdown(self) -> bool:
        with self._lock:
            return self._shutdown.is_set() and not self._user_cancelled

    def _run(self, run_id: int, kind: str, source_json: str, options_json: str) -> None:
        try:
            spec = store.spec_from_row(kind, source_json, options_json)
            settings = spec.settings(self._settings.current)
        except ConfigError as error:
            log_failure(log, "run refused", error, run_id=run_id)
            refused = RunResult(outcome=RunOutcome.SETUP_FAILED, error=str(error))
            end_run(kind, refused, engine=self._engine, run_id=run_id)
            return
        result = execute(
            spec,
            settings,
            engine=self._engine,
            client=self._client(),
            run_id=run_id,
            pause=self._pause,
            stop=self._halt,
            shutting_down=self._stopped_by_shutdown,
            tools=self._tools,
            announce=False,
        )
        if result.outcome is RunOutcome.INTERRUPTED:
            try:
                store.requeue_unstarted(self._engine, run_id)
            except SQLAlchemyError as error:
                log_failure(log, "interrupted run not put back in the queue", error, run_id=run_id)
