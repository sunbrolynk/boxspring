"""Who and what a log line belongs to: the request, operation, actor and run of this context."""

# Standard library
import logging
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    # Internal
    from app.core.logging.operation import Op

current_request: ContextVar[str | None] = ContextVar("current_request", default=None)
current_op: ContextVar["Op | None"] = ContextVar("current_op", default=None)
current_actor: ContextVar[str | None] = ContextVar("current_actor", default=None)
current_run: ContextVar[int | None] = ContextVar("current_run", default=None)


def new_id() -> str:
    """A request or operation id: 8 hex characters."""
    return secrets.token_hex(4)


@contextmanager
def bound(op: "Op", actor: str | None = None) -> Iterator[None]:
    """Mark every line of the block with op's id and, when given, actor."""
    op_token = current_op.set(op)
    actor_token = None if actor is None else current_actor.set(actor)
    try:
        yield
    finally:
        if actor_token is not None:
            current_actor.reset(actor_token)
        current_op.reset(op_token)


def context_text() -> str:
    """` req=... op=... actor=... run=...` for this context, unset keys left out."""
    op = current_op.get()
    values = (
        ("req", current_request.get()),
        ("op", None if op is None else op.id),
        ("actor", current_actor.get()),
        ("run", current_run.get()),
    )
    return "".join(f" {key}={value}" for key, value in values if value is not None)


class ContextFilter(logging.Filter):
    """Stamps record.context; every handler carries one, so every file shows the same keys."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.context = context_text()
        return True
