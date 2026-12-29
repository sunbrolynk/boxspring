"""The FastAPI app: create_app builds it, its lifespan owns the server's shared objects.

The caller (`python -m app.cli serve`) holds the instance lock, has opened the database,
loaded the stored settings and, while no account exists, written the setup code. The lifespan
then recovers runs a dead process left running, prunes the run history and ended sessions,
builds the shared clients, checks the API key and starts the run worker. Shutdown stops the worker before its run's next page or gallery, then closes the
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
from app.api.middleware import AuthGate, Guard
from app.api.routes.account.router import router as account_router
from app.api.routes.health.router import router as health_router
from app.api.routes.runs.router import router as runs_router
from app.api.routes.session.router import router as session_router
from app.api.routes.settings.router import router as settings_router
from app.api.routes.setup.router import router as setup_router
from app.api.routes.system.router import router as system_router
from app.api.routes.tokens.router import router as tokens_router
from app.services.auth.passwords import dummy_hash
from app.services.nhentai.client import ImageClient
from app.services.runs.store import recover_runs
from app.services.runtime import ClientFactory, Runtime, default_client
from app.services.settings import SettingsService

API_PREFIX = "/api/v1"
# The only HOST values serve accepts.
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
    setup_digest: bytes | None = None,
) -> FastAPI:
    """Build the app on an open database whose instance lock the caller holds.

    setup_digest is the SHA-256 of the setup code written for this start, None once an
    account exists.
    """

    def start(stack: ExitStack) -> Runtime:
        recover_runs(engine)
        # Computed now, so the first login for an unknown name costs no more than any other.
        dummy_hash()
        runtime = Runtime(
            engine,
            settings,
            client_factory=client_factory,
            images=images,
            clock=clock,
            sleep=sleep,
            setup_digest=setup_digest,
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
        # Served by a route that needs a credential instead.
        openapi_url=None,
        docs_url=None,
        redoc_url=None,
    )
    errors.install(app)
    routers = (
        health_router,
        system_router,
        settings_router,
        runs_router,
        setup_router,
        session_router,
        account_router,
        tokens_router,
    )
    for router in routers:
        app.include_router(router, prefix=API_PREFIX)
    app.add_middleware(AuthGate)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=ALLOWED_HOSTS)
    # Added last, so it wraps everything, the Host refusal included.
    app.add_middleware(Guard, access_log=settings.current.access_log)
    return app
