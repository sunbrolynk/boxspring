"""The FastAPI app: create_app builds it, its lifespan owns the server's shared objects.

The lifespan starts in this order: logging, the instance lock and the database (unless the
caller already holds them and passes engine), stored settings, recovery of runs a dead
process left running, the run history prune, the shared clients, the API key check and the
run worker. Shutdown stops the worker after its current gallery, then closes the clients.
"""

# Standard library
import logging
import time
from collections.abc import AsyncIterator, Callable
from contextlib import ExitStack, asynccontextmanager

# Third party
from fastapi import FastAPI
from sqlalchemy import Engine

# Internal
from app import __version__
from app.api import errors
from app.api.middleware import Guard
from app.api.routes.health.router import router as health_router
from app.api.routes.runs.router import router as runs_router
from app.api.routes.settings.router import router as settings_router
from app.api.routes.system.router import router as system_router
from app.core.config import Settings, load_settings
from app.core.instance import instance_lock
from app.core.logging import configure_logging, log_failure
from app.db.adopt import prepare_database
from app.services.nhentai.client import ImageClient
from app.services.runs.store import recover_runs
from app.services.runtime import ClientFactory, Runtime, default_client
from app.services.settings import SettingsService

log = logging.getLogger(__name__)

API_PREFIX = "/api/v1"


def create_app(
    *,
    loaded: Settings | None = None,
    engine: Engine | None = None,
    settings: SettingsService | None = None,
    client_factory: ClientFactory = default_client,
    images: ImageClient | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    start_worker: bool = True,
) -> FastAPI:
    """Build the app. A caller passing engine already holds the instance lock for it.

    settings, when given, is already loaded; otherwise the lifespan loads it from engine.
    """
    base = load_settings() if loaded is None else loaded

    def start(stack: ExitStack) -> Runtime:
        database = engine
        if database is None:
            configure_logging(base.debug, base.log_path)
            stack.enter_context(instance_lock(base.database_path))
            database = prepare_database(base.database_path)
            stack.callback(database.dispose)
        service = settings
        if service is None:
            service = SettingsService(database)
            service.load(base)
        recover_runs(database)
        runtime = Runtime(
            database,
            service,
            client_factory=client_factory,
            images=images,
            clock=clock,
            sleep=sleep,
        )
        stack.callback(runtime.close)
        runtime.prune()
        runtime.check_key()
        if start_worker:
            runtime.worker.start()
        return runtime

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        stack = ExitStack()
        try:
            app.state.runtime = start(stack)
        except Exception as error:
            stack.close()
            log_failure(log, "server start failed", error)
            raise
        log.info("server start version=%s", __version__)
        try:
            yield
        finally:
            stack.close()
            log.info("server stop")

    app = FastAPI(
        title="nhentai-archivist",
        version=__version__,
        lifespan=lifespan,
        openapi_url=f"{API_PREFIX}/openapi.json",
        docs_url=None,
        redoc_url=None,
    )
    errors.install(app)
    for router in (health_router, system_router, settings_router, runs_router):
        app.include_router(router, prefix=API_PREFIX)
    app.add_middleware(Guard, access_log=base.access_log)
    return app
