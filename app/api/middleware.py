"""Every HTTP exchange: a body size cap, security headers and the optional access line."""

# Standard library
import logging
import time
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

# Third party
from fastapi import HTTPException

log = logging.getLogger("app.access")

Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[MutableMapping[str, Any], Receive, Send], Awaitable[None]]

MAX_BODY_BYTES = 1024 * 1024
HEALTH_PATH = "/api/v1/health"
SECURITY_HEADERS = [
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
    (b"cache-control", b"no-store"),
]
TOO_LARGE = f"request body larger than {MAX_BODY_BYTES} bytes"


class Guard:
    """Refuses bodies over MAX_BODY_BYTES, counting the bytes that really arrive."""

    def __init__(self, app: ASGIApp, access_log: bool) -> None:
        self.app = app
        self.access_log = access_log

    async def __call__(self, scope: MutableMapping[str, Any], receive: Receive, send: Send) -> None:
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
            if _declared_length(scope) > MAX_BODY_BYTES:
                await _too_large(send_guarded)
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


def _declared_length(scope: MutableMapping[str, Any]) -> int:
    """Content-Length, 0 when absent; an unreadable value counts as too large."""
    for name, value in scope["headers"]:
        if name == b"content-length":
            return int(value) if value.isdigit() else MAX_BODY_BYTES + 1
    return 0


async def _too_large(send: Send) -> None:
    body = b'{"detail":"' + TOO_LARGE.encode() + b'"}'
    await send(
        {
            "type": "http.response.start",
            "status": 413,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})
