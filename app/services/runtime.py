"""Everything the server holds for its lifetime: one pacer, one API client, one image client,
one pause, one run worker and one login throttle, plus the run queue, key and setup operations
the API calls.
"""

# Standard library
import logging
import threading
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from typing import Any

# Third party
from sqlalchemy import Engine, text
from sqlalchemy.exc import SQLAlchemyError

# Internal
from app import __version__
from app.core.config import MAX_WORKERS, ConfigError, SecretStr
from app.core.logging import log_failure, operation
from app.db.session import write
from app.services.auth import setup
from app.services.auth.accounts import Client
from app.services.auth.credentials import prune_sessions
from app.services.auth.errors import SetupClosedError
from app.services.auth.throttle import Throttle
from app.services.library.pages import Pause
from app.services.logs.reader import read_run_log
from app.services.logs.retention import apply_retention
from app.services.nhentai.client import ImageClient, KeyState, NhentaiClient, Pacer
from app.services.runs import store
from app.services.runs.spec import RunKind, RunSpec, TooManyIdsError
from app.services.runs.worker import Worker
from app.services.settings import MB, SettingsService

log = logging.getLogger(__name__)

MAX_QUEUED_RUNS = 1000
KEY_CHECK_WAIT_SECONDS = 10.0
WORKER_STOP_SECONDS = 30.0

ClientFactory = Callable[[SecretStr | None, Pacer], NhentaiClient]


class NotFoundError(Exception):
    """No such run, session or token, or a run's log is gone; code, when set, names which for a
    client that tests it.
    """

    def __init__(self, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


class QueueFullError(Exception):
    """MAX_QUEUED_RUNS are already waiting."""


class RunStateError(Exception):
    """The run is no longer in a state the request applies to."""


def _unknown_run(run_id: int) -> NotFoundError:
    return NotFoundError(f"run {run_id} not found", "RUN_NOT_FOUND")


def default_client(key: SecretStr | None, pacer: Pacer) -> NhentaiClient:
    return NhentaiClient(key, pacer=pacer)


class Runtime:
    """The server's shared objects; build it after the database and settings are ready."""

    def __init__(
        self,
        engine: Engine,
        settings: SettingsService,
        *,
        client_factory: ClientFactory = default_client,
        images: ImageClient | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        setup_digest: bytes | None = None,
    ) -> None:
        self.engine = engine
        self.settings = settings
        self._clock = clock
        self._started = clock()
        self._client_factory = client_factory
        self.pacer = Pacer(clock=clock, sleep=sleep)
        self._client_lock = threading.Lock()
        self._client = client_factory(settings.current.nhentai_api_key, self.pacer)
        self._retired: list[NhentaiClient] = []
        self.images = ImageClient(MAX_WORKERS) if images is None else images
        self.pause = Pause(sleep=sleep, clock=clock)
        self._healthy: bool | None = None
        self.throttle = Throttle(clock)
        self._setup_lock = threading.Lock()
        self._setup_digest = setup_digest
        self.worker = Worker(
            engine, settings, lambda: self.client, self.images, self.pause, self.housekeeping
        )

    @property
    def client(self) -> NhentaiClient:
        with self._client_lock:
            return self._client

    def check_key(self, max_wait: float | None = None) -> KeyState:
        return self.client.check_key(max_wait)

    def set_api_key(self, value: str | None) -> KeyState:
        """Store the key, rebuild the API client with it and check it with GET /user."""
        settings = self.settings.set_api_key(value)
        key = settings.nhentai_api_key
        with self._client_lock:
            self._retired.append(self._client)
            self._client = self._client_factory(key, self.pacer)
            self.pacer.key_state = KeyState.NONE if key is None else KeyState.UNVERIFIED
        return self.check_key(KEY_CHECK_WAIT_SECONDS)

    def claim_setup(self, code: str, username: str, password: str, client: Client) -> str:
        """Create the first account with the setup code; the code works once, then never."""
        with self._setup_lock:
            try:
                secret = setup.claim(
                    self.engine,
                    self._setup_digest,
                    self.throttle,
                    code,
                    username,
                    password,
                    database_path=self.settings.current.database_path,
                    client=client,
                )
            except SetupClosedError:
                self._setup_digest = None
                raise
            self._setup_digest = None
        return secret

    def housekeeping(self) -> None:
        """After each run: close API clients a key change replaced, prune the run history and
        the log folder."""
        with self._client_lock:
            retired, self._retired = self._retired, []
        for client in retired:
            client.close()
        self.prune()

    def active_runs(self) -> set[int]:
        """The runs whose log files a handler may still be writing."""
        current = self.worker.current
        return store.unfinished_ids(self.engine) | ({current} if current is not None else set())

    def prune(self) -> None:
        """Drop old run history, ended sessions and the log files retention lets go; a
        database failure is logged, not raised."""
        with operation("prune", "server", logger=log) as op:
            try:
                with write(self.engine) as connection:
                    op.set(sessions=prune_sessions(connection))
            except SQLAlchemyError as error:
                log_failure(log, "session prune failed", error)
                op.failed("session prune failed")
            settings = self.settings.current
            try:
                runs = store.prune(
                    self.engine,
                    settings.history_keep_days,
                    settings.history_keep_runs,
                    settings.log_path,
                )
                op.set(runs=len(runs))
            except SQLAlchemyError as error:
                log_failure(log, "run history prune failed", error)
                op.failed("run history prune failed")
            try:
                active = self.active_runs()
            except SQLAlchemyError as error:
                log_failure(log, "log retention skipped: running runs unknown", error)
                op.failed("log retention skipped")
                return
        apply_retention(
            settings.log_path,
            server_files=settings.server_log_files,
            security_days=settings.security_log_days,
            max_bytes=settings.log_max_mb * MB,
            active_runs=active,
        )

    def close(self) -> None:
        self.worker.stop(WORKER_STOP_SECONDS)
        with self._client_lock:
            for client in [*self._retired, self._client]:
                client.close()
            self._retired = []
        self.images.close()

    def healthy(self) -> bool:
        """SELECT 1 against the database; a change of state is logged once."""
        try:
            with self.engine.connect() as connection:
                connection.execute(text("SELECT 1"))
            healthy = True
        except SQLAlchemyError as error:
            healthy = False
            if self._healthy is not False:
                log_failure(log, "health check failed", error)
        if healthy and self._healthy is False:
            log.info("health check recovered")
        self._healthy = healthy
        return healthy

    def system(self) -> dict[str, Any]:
        return {
            "version": __version__,
            "log_dir": str(self.settings.current.log_path),
            "uptime_seconds": int(self._clock() - self._started),
            "nhentai_key_state": self.pacer.key_state.value,
            "timezone": self.settings.timezone(),
        }

    def enqueue(
        self,
        kind: RunKind,
        ids: Sequence[int] | None,
        tags: Sequence[str] | None,
        overrides: Mapping[str, object],
    ) -> dict[str, Any]:
        """Queue a run from the API and wake the worker; returns the run as the API shows it."""
        try:
            spec = RunSpec(
                kind,
                ids=None if ids is None else tuple(ids),
                tags=None if tags is None else tuple(tags),
                overrides=dict(overrides),
            )
            effective = spec.settings(self.settings.current)
            if store.count_queued(self.engine) >= MAX_QUEUED_RUNS:
                raise QueueFullError(f"{MAX_QUEUED_RUNS} runs are already queued")
        except TooManyIdsError as error:
            log_failure(log, "run refused", error, level=logging.WARNING, kind=kind)
            raise
        except (ValueError, ConfigError, QueueFullError) as error:
            log_failure(log, "run refused", error, level=logging.WARNING, kind=kind)
            if isinstance(error, ValueError):
                raise ConfigError(str(error)) from None
            raise
        run_id = store.create_run(self.engine, spec, effective, "api")
        self.worker.wake()
        return self.run(run_id)

    def runs(
        self,
        limit: int,
        before: int | None,
        statuses: Collection[str] | None = None,
        kind: RunKind | None = None,
    ) -> dict[str, Any]:
        return store.list_runs(self.engine, limit, before, statuses, kind)

    def run(self, run_id: int) -> dict[str, Any]:
        found = store.get_run(self.engine, run_id)
        if found is None:
            raise _unknown_run(run_id)
        return found

    def run_galleries(
        self, run_id: int, statuses: Collection[str] | None, limit: int, after: int | None
    ) -> dict[str, Any]:
        found = store.list_items(self.engine, run_id, statuses, limit, after)
        if found is None:
            raise _unknown_run(run_id)
        return found

    def cancel(self, run_id: int) -> dict[str, Any]:
        """Cancel a queued run at once, or stop the running one before its next gallery."""
        status = self.run(run_id)["status"]
        if status == "queued" and store.cancel_queued(self.engine, run_id):
            log.info("run cancelled before start run_id=%d", run_id)
        elif not self.worker.cancel(run_id):
            error = RunStateError(f"run {run_id} is {self.run(run_id)['status']}")
            log_failure(log, "run cancel refused", error, level=logging.WARNING, run_id=run_id)
            raise error
        return self.run(run_id)

    def run_log(self, run_id: int, offset: int) -> tuple[bytes, int]:
        self.run(run_id)
        found = read_run_log(self.settings.current.log_path, run_id, offset)
        if found is None:
            raise NotFoundError(f"run {run_id} has no log", "RUN_LOG_NOT_FOUND")
        return found
