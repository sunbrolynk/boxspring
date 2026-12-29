"""Every HTTP exchange: a cross-site check, a body size cap, security headers, the optional
access line, and the gate that refuses anything not public without a valid credential.
"""

# Standard library
import logging
import time

# Third party
from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

# Internal
from app.api.deps import UNAUTHENTICATED
from app.core.logging import log_failure
from app.core.validation import parse_decimal
from app.services.auth.accounts import has_account
from app.services.auth.credentials import SESSION_COOKIE, authenticate

log = logging.getLogger("app.access")
gate_log = logging.getLogger("app.auth")

MAX_BODY_BYTES = 1024 * 1024
# A longer Content-Length counts as too large without being read: int() refuses over 4300 digits.
LENGTH_DIGITS = 19
HEALTH_PATH = "/api/health"
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
FORWARDED_HEADERS = frozenset({b"x-forwarded-for", b"x-forwarded-proto"})
SAME_SITE = (b"same-origin", b"none")
SECURITY_HEADERS = [
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
    (b"cache-control", b"no-store"),
    (b"x-frame-options", b"DENY"),
    (b"cross-origin-resource-policy", b"same-origin"),
]
TOO_LARGE = f"request body larger than {MAX_BODY_BYTES} bytes"
CROSS_SITE = b'{"detail":"cross-site request refused"}'
API_PATHS = "/api/"
DATABASE_BUSY = b'{"detail":"the database is busy or unavailable; try again"}'
# Every request not listed here needs a valid session or API token before any route sees it.
PUBLIC = frozenset(
    {
        ("GET", HEALTH_PATH),
        ("POST", "/api/setup"),
        ("POST", "/api/session"),
    }
)


class Guard:
    """Refuses cross-site writes and bodies over MAX_BODY_BYTES, counting what really arrives.

    Without trusted proxies, the first request that carries forwarding headers logs one
    warning: a proxy is in front that the server does not know about.
    """

    def __init__(self, app: ASGIApp, access_log: bool, proxied: bool) -> None:
        self.app = app
        self.access_log = access_log
        self.proxied = proxied
        self.proxy_warned = False

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if not (self.proxied or self.proxy_warned) and any(
            name in FORWARDED_HEADERS for name, _value in scope["headers"]
        ):
            self.proxy_warned = True
            log.warning(
                "a request came through a proxy but TRUSTED_PROXIES is not set: every client "
                "shares the proxy's address for login throttling and cookies are not marked "
                "Secure; set TRUSTED_PROXIES to the proxy's address"
            )
        started = time.perf_counter()
        status = 0

        async def send_guarded(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message["headers"] = [*message.get("headers", []), *SECURITY_HEADERS]
            await send(message)

        received = 0

        async def receive_capped() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > MAX_BODY_BYTES:
                    raise HTTPException(413, TOO_LARGE)
            return message

        try:
            if _cross_site(scope):
                await _refuse(send_guarded, 403, b"application/json", CROSS_SITE)
            elif _declared_length(scope) > MAX_BODY_BYTES:
                body = b'{"detail":"' + TOO_LARGE.encode() + b'"}'
                await _refuse(send_guarded, 413, b"application/json", body)
            else:
                await self.app(scope, receive_capped, send_guarded)
        finally:
            # The path only: a query string could carry something private.
            if self.access_log and scope["path"] != HEALTH_PATH:
                log.info(
                    "request method=%s path=%s status=%d ms=%d",
                    scope["method"],
                    scope["path"],
                    status,
                    (time.perf_counter() - started) * 1000,
                )


def _cross_site(scope: Scope) -> bool:
    """True for a write a browser sent from another site.

    Sec-Fetch-Site decides when the browser sent it; otherwise Origin must be this server.
    Scripts send neither header and pass.
    """
    if scope["method"] not in UNSAFE_METHODS:
        return False
    headers = dict(scope["headers"])
    fetch_site = headers.get(b"sec-fetch-site")
    if fetch_site is not None:
        return fetch_site not in SAME_SITE
    origin: bytes | None = headers.get(b"origin")
    if origin is None:
        return False
    own: bytes = scope["scheme"].encode() + b"://" + headers.get(b"host", b"")
    return origin != own


def _declared_length(scope: Scope) -> int:
    """Content-Length, 0 when absent; an unreadable value counts as too large."""
    for name, value in scope["headers"]:
        if name == b"content-length":
            length = parse_decimal(value.decode("latin-1"), max_digits=LENGTH_DIGITS)
            return MAX_BODY_BYTES + 1 if length is None else length
    return 0


async def _refuse(
    send: Send,
    status: int,
    content_type: bytes,
    body: bytes,
    headers: list[tuple[bytes, bytes]] | None = None,
) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", content_type),
                (b"content-length", str(len(body)).encode()),
                *(headers or []),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


class AuthGate:
    """Default deny: a request off the PUBLIC list without a valid credential never reaches
    the app. The API answers 401; any other path is sent to the setup or login page, and an
    unknown path is refused the same way rather than answering 404.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan" or (
            scope["type"] == "http" and (scope["method"], scope["path"]) in PUBLIC
        ):
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":
            await send({"type": "websocket.close", "code": 1008})
            return
        request = Request(scope)
        engine = scope["app"].state.runtime.engine
        try:
            caller = await run_in_threadpool(
                authenticate,
                engine,
                request.headers.get("authorization"),
                request.cookies.get(SESSION_COOKIE),
            )
            page = None
            if caller is None and not scope["path"].startswith(API_PATHS):
                page = b"/login" if await run_in_threadpool(has_account, engine) else b"/setup"
        except SQLAlchemyError as error:
            log_failure(gate_log, "credential check failed on the database", error)
            await _refuse(send, 503, b"application/json", DATABASE_BUSY)
            return
        if caller is not None:
            await self.app(scope, receive, send)
        elif page is None:
            body = b'{"detail":"' + UNAUTHENTICATED.encode() + b'"}'
            await _refuse(send, 401, b"application/json", body, [(b"www-authenticate", b"Bearer")])
        else:
            await _refuse(send, 302, b"text/plain", b"", [(b"location", page)])
