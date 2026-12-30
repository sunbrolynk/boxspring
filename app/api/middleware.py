"""Every HTTP exchange: a request id, a cross-site check, a body size cap, the security headers
a response did not set itself, the optional access line, the Host check, the gate that refuses
anything not public without a valid credential, and one operation around every write a route
answers.
"""

# Standard library
import ipaddress
import json
import logging
import time
from urllib.parse import parse_qs

# Third party
from fastapi import HTTPException
from fastapi.routing import iter_route_contexts
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.routing import Match
from starlette.types import ASGIApp, Message, Receive, Scope, Send

# Internal
from app.api.deps import UNAUTHENTICATED, actor
from app.api.errors import DATABASE_BUSY
from app.api.schemas import ErrorBody
from app.core.logging import (
    SLOW_HTTP_WRITE_SECONDS,
    budgeted,
    current_request,
    log_failure,
    new_id,
    operation,
)
from app.core.validation import parse_decimal
from app.services.auth.accounts import has_account
from app.services.auth.credentials import SESSION_COOKIE, authenticate

log = logging.getLogger("app.access")
# Its own budget, so these server.log lines never spend the one security.log keeps.
REFUSED_PUBLIC_WRITE = "refused public write"
gate_log = logging.getLogger("app.auth")

MAX_BODY_BYTES = 1024 * 1024
# A longer Content-Length counts as too large without being read: int() refuses over 4300 digits.
LENGTH_DIGITS = 19
HEALTH_PATH = "/api/health"
LOG_FILE_PATH = "/api/logs/file"
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
FORWARDED_HEADERS = frozenset({b"x-forwarded-for", b"x-forwarded-proto"})
HOST_PASSED = "app.host_passed"
MAX_REFUSED_NAMES = 32
SHOWN_HOST_CHARS = 100
SAME_SITE = (b"same-origin", b"none")
SECURITY_HEADERS = [
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
    (b"cache-control", b"no-store"),
    (b"x-frame-options", b"DENY"),
    (b"cross-origin-resource-policy", b"same-origin"),
]
TOO_LARGE = f"request body larger than {MAX_BODY_BYTES} bytes"
API_PATHS = "/api/"
LOGIN_PAGE = "/login"
SETUP_PAGE = "/setup"
FAVICON = "/favicon.ico"
# The built web interface's hashed files, every one public: the sign-in page needs them.
ASSETS = "/assets/"


def _json(body: ErrorBody) -> bytes:
    return json.dumps(body, separators=(",", ":")).encode()


CROSS_SITE = _json({"detail": "cross-site request refused", "code": "CROSS_SITE"})
BODY_TOO_LARGE = _json({"detail": TOO_LARGE, "code": "TOO_LARGE"})
NOT_SIGNED_IN = _json({"detail": UNAUTHENTICATED, "code": "UNAUTHENTICATED"})
BUSY = _json(DATABASE_BUSY)
# With GET under ASSETS, the only requests that reach a route without a session or API token.
PUBLIC = frozenset(
    {
        ("GET", HEALTH_PATH),
        ("GET", "/api/setup"),
        ("POST", "/api/setup"),
        ("POST", "/api/session"),
        ("GET", LOGIN_PAGE),
        ("GET", SETUP_PAGE),
        ("GET", FAVICON),
    }
)


class Guard:
    """Refuses cross-site writes and bodies over MAX_BODY_BYTES, counting what really arrives,
    and adds each of SECURITY_HEADERS a response did not set itself.

    The first request whose forwarding headers go unused logs one warning: TRUSTED_PROXIES is
    unset, or the address that sent them is not in it.
    """

    def __init__(self, app: ASGIApp, access_log: bool, trusted_proxies: tuple[str, ...]) -> None:
        self.app = app
        self.access_log = access_log
        self.networks = [ipaddress.ip_network(entry) for entry in trusted_proxies]
        self.proxy_warned = False

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # Reset here, or a streaming response could carry this id into the next request.
        request = current_request.set(new_id())
        try:
            await self._guard(scope, receive, send)
        finally:
            current_request.reset(request)

    async def _guard(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not self.proxy_warned:
            self._warn_about_proxy(scope)
        started = time.perf_counter()
        status = 0

        async def send_guarded(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = message.get("headers", [])
                present = {name for name, _value in headers}
                message["headers"] = [
                    *headers,
                    *(header for header in SECURITY_HEADERS if header[0] not in present),
                ]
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
                await _refuse(send_guarded, 413, b"application/json", BODY_TOO_LARGE)
            else:
                await self.app(scope, receive_capped, send_guarded)
        finally:
            # The path only: a query string could carry something private.
            if self.access_log and not (200 <= status < 300 and _quiet(scope)):
                log.info(
                    "request method=%s path=%s status=%d ms=%d",
                    scope["method"],
                    scope["path"],
                    status,
                    (time.perf_counter() - started) * 1000,
                )

    def _warn_about_proxy(self, scope: Scope) -> None:
        if not any(name in FORWARDED_HEADERS for name, _value in scope["headers"]):
            return
        if not self.networks:
            gate_log.warning(
                "a request likely came through a proxy but TRUSTED_PROXIES is not set: every "
                "client shares the proxy's address for login throttling, cookies are not marked "
                "Secure and writes from an HTTPS page may be refused as cross-site; set "
                "TRUSTED_PROXIES to the proxy's address"
            )
        else:
            peer = _ignored_peer(scope, self.networks)
            if peer is None:
                return
            gate_log.warning(
                "a request from %s carried forwarding headers that were ignored because that "
                "address is not in TRUSTED_PROXIES; add it to TRUSTED_PROXIES if it is your proxy",
                peer,
            )
        self.proxy_warned = True


class HostCheck(TrustedHostMiddleware):
    """Starlette's Host check, with a warning naming each refused Host.

    Each of the first MAX_REFUSED_NAMES names is logged once; every refusal shares one warning
    budget, so a flood of made-up names cannot fill the log.
    """

    def __init__(self, app: ASGIApp, allowed_hosts: list[str]) -> None:
        super().__init__(app, allowed_hosts=allowed_hosts, www_redirect=False)

        async def passed(scope: Scope, receive: Receive, send: Send) -> None:
            scope[HOST_PASSED] = True
            await app(scope, receive, send)

        self.app = passed
        self.refused: set[str] = set()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await super().__call__(scope, receive, send)
        if scope["type"] in ("http", "websocket") and not scope.get(HOST_PASSED):
            self._log_refused(scope)

    def _log_refused(self, scope: Scope) -> None:
        raw = next((value for name, value in scope["headers"] if name == b"host"), None)
        shown = "(none)" if raw is None else _printable(raw.decode("latin-1"))
        if shown in self.refused:
            return
        logged = budgeted(
            gate_log,
            "refused host",
            "refused host=%s: add the name to ALLOWED_HOSTS if this server is reached by it",
            shown,
        )
        if logged and len(self.refused) < MAX_REFUSED_NAMES:
            self.refused.add(shown)


def _printable(value: str) -> str:
    """value cut to SHOWN_HOST_CHARS, anything but printable ASCII escaped: it is the client's."""
    cut = value[:SHOWN_HOST_CHARS]
    shown = "".join(char if " " < char <= "~" else f"\\x{ord(char):02x}" for char in cut)
    return shown + "..." if len(value) > SHOWN_HOST_CHARS else shown


def _ignored_peer(
    scope: Scope, networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network]
) -> str | None:
    """The connecting address when uvicorn left its forwarding headers unused, else None.

    uvicorn replaces the client with an X-Forwarded-For entry only for a trusted peer, so a
    client still outside the trusted networks and not taken from that header is the peer.
    """
    client = scope.get("client")
    if client is None:
        return None
    host: str = client[0]
    try:
        if any(ipaddress.ip_address(host) in network for network in networks):
            return None
    except ValueError:
        pass
    forwarded = [
        entry.strip()
        for name, value in scope["headers"]
        if name == b"x-forwarded-for"
        for entry in value.decode("latin-1").split(",")
    ]
    if any(entry == host or entry.startswith((f"{host}:", f"[{host}]")) for entry in forwarded):
        return None
    return host


def _quiet(scope: Scope) -> bool:
    """True for a live log view's poll, which would otherwise fill the log it shows with its own
    lines. Only an answered poll stays out of the log: a refused one is logged like any request.
    """
    query = parse_qs(scope["query_string"].decode("latin-1"))
    return scope["method"] == "GET" and scope["path"] == LOG_FILE_PATH and "after" in query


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
    """Default deny: a request neither on the PUBLIC list nor a GET under ASSETS never reaches
    the app without a valid credential. The API answers 401; any other path is sent to the login page, or the
    setup page before any account exists, and an unknown path is refused the same way rather
    than answering 404.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan" or (scope["type"] == "http" and _public(scope)):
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
            page: str | None = None
            if caller is None and not scope["path"].startswith(API_PATHS):
                page = LOGIN_PAGE if await run_in_threadpool(has_account, engine) else SETUP_PAGE
        except SQLAlchemyError as error:
            log_failure(gate_log, "credential check failed on the database", error)
            await _refuse(send, 503, b"application/json", BUSY)
            return
        if caller is not None:
            scope.setdefault("state", {})["caller"] = caller
            await self.app(scope, receive, send)
            return
        if scope["method"] in UNSAFE_METHODS:
            budgeted(
                gate_log,
                "refused write",
                "refused write without a valid credential method=%s path=%s",
                scope["method"],
                scope["path"],
            )
        if page is None:
            await _refuse(
                send, 401, b"application/json", NOT_SIGNED_IN, [(b"www-authenticate", b"Bearer")]
            )
        else:
            await _refuse(send, 302, b"text/plain", b"", [(b"location", page.encode())])


def _public(scope: Scope) -> bool:
    method, path = scope["method"], scope["path"]
    return (method, path) in PUBLIC or (method == "GET" and path.startswith(ASSETS))


class WriteOperation:
    """One operation, named by its route, around every write a route answers: 4xx ends it
    refused, 5xx, an exception or no response at all failed. A write without a credential logs
    only its end line, and its refusals have a warning budget of their own.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        name = _write_route(scope)
        if name is None:
            await self.app(scope, receive, send)
            return
        status = 0

        async def send_status(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        caller = scope.get("state", {}).get("caller")
        with operation(
            name,
            None if caller is None else actor(caller),
            slow_seconds=SLOW_HTTP_WRITE_SECONDS,
            refusal_budget=REFUSED_PUBLIC_WRITE if caller is None else None,
        ) as op:
            await self.app(scope, receive, send_status)
            op.set(status=status)
            if status == 0:
                op.failed("no response started")
            elif status >= 500:
                op.failed(f"status {status}")
            elif status >= 400:
                op.refused(f"status {status}")


def _write_route(scope: Scope) -> str | None:
    """The name of the route that will answer this write, matched as the router matches it."""
    if scope["type"] != "http" or scope["method"] not in UNSAFE_METHODS:
        return None
    for route in iter_route_contexts(scope["app"].routes):
        match, _child = route.matches(scope)
        if match is Match.FULL:
            name: str | None = route.name
            return name
    return None
