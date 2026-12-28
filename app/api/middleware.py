"""Every HTTP exchange: a cross-site check, a body size cap, security headers and the
optional access line.
"""

# Standard library
import logging
import time

# Third party
from fastapi import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

log = logging.getLogger("app.access")

MAX_BODY_BYTES = 1024 * 1024
HEALTH_PATH = "/api/v1/health"
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
SAME_SITE = (b"same-origin", b"none")
SECURITY_HEADERS = [
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
    (b"cache-control", b"no-store"),
]
TOO_LARGE = f"request body larger than {MAX_BODY_BYTES} bytes"
CROSS_SITE = b'{"detail":"cross-site request refused"}'


class Guard:
    """Refuses cross-site writes and bodies over MAX_BODY_BYTES, counting what really arrives."""

    def __init__(self, app: ASGIApp, access_log: bool) -> None:
        self.app = app
        self.access_log = access_log

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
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
            return int(value) if value.isdigit() else MAX_BODY_BYTES + 1
    return 0


async def _refuse(send: Send, status: int, content_type: bytes, body: bytes) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", content_type),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})
