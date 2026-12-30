"""The FastAPI app: create_app builds it, its lifespan owns the server's shared objects.

The caller (`python -m app.cli serve`) holds the instance lock, has opened the database,
loaded the stored settings and, while no account exists, written the setup code. The lifespan
then recovers runs a dead process left running, prunes the run history, ended sessions and
old log files, builds the shared clients, checks the API key and starts the run worker.
Shutdown stops the worker before its run's next page or gallery, then closes the clients.
"""

# Standard library
import time
from collections.abc import AsyncIterator, Callable
from contextlib import ExitStack, asynccontextmanager
from pathlib import Path
from typing import Any

# Third party
from fastapi import FastAPI
from fastapi.routing import APIRoute
from sqlalchemy import Engine
from starlette.types import Lifespan

# Internal
from app import __version__
from app.api import errors
from app.api.middleware import AuthGate, Guard, HostCheck, WriteOperation
from app.api.routes.account.router import router as account_router
from app.api.routes.covers.router import router as covers_router
from app.api.routes.galleries.router import router as galleries_router
from app.api.routes.health.router import router as health_router
from app.api.routes.logs.router import router as logs_router
from app.api.routes.pages.router import router as pages_router
from app.api.routes.runs.router import router as runs_router
from app.api.routes.session.router import router as session_router
from app.api.routes.settings.router import router as settings_router
from app.api.routes.setup.router import router as setup_router
from app.api.routes.storage.router import router as storage_router
from app.api.routes.system.router import router as system_router
from app.api.routes.tags.router import router as tags_router
from app.api.routes.tokens.router import router as tokens_router
from app.core.config import allowed_hosts
from app.services.auth.passwords import dummy_hash
from app.services.nhentai.client import ImageClient
from app.services.runs.store import recover_runs
from app.services.runtime import ClientFactory, Runtime, default_client
from app.services.settings import SettingsService

API_PREFIX = "/api"
# Fixed beside the app package rather than a setting, so no configuration can point the public
# file routes at another folder.
WEB_ROOT = Path(__file__).resolve().parent.parent / "frontend" / "dist"
ROUTERS = (
    health_router,
    system_router,
    settings_router,
    runs_router,
    logs_router,
    setup_router,
    session_router,
    account_router,
    tokens_router,
    covers_router,
    storage_router,
    galleries_router,
    tags_router,
)


class Api(FastAPI):
    """FastAPI with the refusals described in its OpenAPI document."""

    def openapi(self) -> dict[str, Any]:
        if self.openapi_schema is None:
            self.openapi_schema = errors.document(super().openapi())
        return self.openapi_schema


def _operation_id(route: APIRoute) -> str:
    return route.name


def build_api(lifespan: Lifespan[FastAPI] | None = None) -> FastAPI:
    """The routes, their error answers and the OpenAPI document, with no middleware and nothing
    opened: create_app builds the server on this, and `python -m app.cli openapi` reads it.
    """
    app = Api(
        title="Boxspring",
        version=__version__,
        lifespan=lifespan,
        # Served by a route that needs a credential instead.
        openapi_url=None,
        docs_url=None,
        redoc_url=None,
        generate_unique_id_function=_operation_id,
    )
    errors.install(app)
    for router in ROUTERS:
        app.include_router(router, prefix=API_PREFIX)
    # Last, so its catch-all page answers only what no API route matched.
    app.include_router(pages_router)
    return app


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
    web_root: Path = WEB_ROOT,
) -> FastAPI:
    """Build the app on an open database whose instance lock the caller holds.

    setup_digest is the SHA-256 of the setup code written for this start, None once an
    account exists. The Host names it answers to and the proxies it trusts come from the
    settings' ALLOWED_HOSTS, HOST and TRUSTED_PROXIES.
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

    app = build_api(lifespan)
    app.state.web_root = web_root
    app.add_middleware(WriteOperation)
    app.add_middleware(AuthGate)
    current = settings.current
    app.add_middleware(HostCheck, allowed_hosts=allowed_hosts(current))
    # Added last, so it wraps everything, the Host refusal included.
    app.add_middleware(
        Guard, access_log=current.access_log, trusted_proxies=current.trusted_proxies
    )
    return app
