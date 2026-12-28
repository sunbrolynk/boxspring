"""The FastAPI app: create_app builds it, its lifespan owns the server's shared objects.

The caller (`python -m app.cli serve`) holds the instance lock, has opened the database and
loaded the stored settings. The lifespan then recovers runs a dead process left running,
prunes the run history, builds the shared clients, checks the API key and starts the run
worker. Shutdown stops the worker before its run's next page or gallery, then closes the
clients.
"""

# Standard library
import time
from collections.abc import AsyncIterator, Callable
from contextlib import ExitStack, asynccontextmanager

# Third party
from fastapi import FastAPI
from sqlalchemy import Engine
from starlette.middleware.trustedhost import TrustedHostMiddleware

# Internal
from app import __version__
from app.api import errors
from app.api.middleware import Guard
from app.api.routes.health.router import router as health_router
from app.api.routes.runs.router import router as runs_router
from app.api.routes.settings.router import router as settings_router
from app.api.routes.system.router import router as system_router
from app.services.nhentai.client import ImageClient
from app.services.runs.store import recover_runs
from app.services.runtime import ClientFactory, Runtime, default_client
from app.services.settings import SettingsService

API_PREFIX = "/api/v1"
# The only HOST values serve accepts until logins exist.
LOOPBACK_HOSTS = ("127.0.0.1", "::1", "localhost")
# Any port: a page on another site that rebinds its own name to 127.0.0.1 still sends that
# name as Host, and is refused.
ALLOWED_HOSTS = [f"[{host}]" if ":" in host else host for host in LOOPBACK_HOSTS]


def create_app(
    *,
    engine: Engine,
    settings: SettingsService,
    client_factory: ClientFactory = default_client,
    images: ImageClient | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    start_worker: bool = True,
) -> FastAPI:
    """Build the app on an open database whose instance lock the caller holds."""

    def start(stack: ExitStack) -> Runtime:
        recover_runs(engine)
        runtime = Runtime(
            engine,
            settings,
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
        # The server's start and end lines belong to serve, which logs this error as its end.
        stack = ExitStack()
        try:
            app.state.runtime = start(stack)
        except Exception as error:
            app.state.start_error = error
            stack.close()
            raise
        try:
            yield
        finally:
            stack.close()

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
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=ALLOWED_HOSTS)
    # Added last, so it wraps everything, the Host refusal included.
    app.add_middleware(Guard, access_log=settings.current.access_log)
    return app
