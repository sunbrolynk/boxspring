"""operation(): one start line and exactly one end line for a unit of work, on every path."""

# Standard library
import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Literal

# Internal
from app.core.logging.budget import budgeted
from app.core.logging.context import bound, current_op, new_id

Outcome = Literal["success", "refused", "failed", "stopped"]
SLOW_HTTP_WRITE_SECONDS = 2.0
SLOW_DB_WRITE_SECONDS = 1.0
SLOW_GALLERY_SECONDS = 300.0
log = logging.getLogger("app.operation")


def fields_text(fields: dict[str, object]) -> tuple[str, tuple[object, ...]]:
    """` key=%s ...` and its arguments; a value with a space, a quote or nothing is quoted."""

    def shown(value: object) -> object:
        text = str(value)
        if text and not any(char.isspace() or char == '"' for char in text):
            return value
        return '"' + text.replace('"', '\\"') + '"'

    return "".join(f" {key}=%s" for key in fields), tuple(shown(v) for v in fields.values())


class Op:
    """The running operation: its id, the fields its end line adds and how it ended."""

    def __init__(self, name: str) -> None:
        self.id = new_id()
        self.name = name
        self.outcome: Outcome = "success"
        self.fields: dict[str, object] = {}
        self.started = time.monotonic()

    def elapsed_ms(self) -> int:
        return int((time.monotonic() - self.started) * 1000)

    def set(self, **fields: object) -> None:
        """Add fields to the end line."""
        self.fields.update(fields)

    def _end(self, outcome: Outcome, reason: str) -> None:
        # The first word on how it ended is the telling one; a later fallback keeps it.
        if self.outcome == "success":
            self.outcome = outcome
            self.fields.setdefault("reason", reason)

    def refused(self, reason: str) -> None:
        """End refused: the request was not carried out, by a rule, not a fault."""
        self._end("refused", reason)

    def failed(self, reason: str) -> None:
        """End failed without an exception reaching the operation."""
        self._end("failed", reason)

    def stopped(self, reason: str) -> None:
        """End stopped: cancelled or shut down before it was done."""
        self._end("stopped", reason)


def elapsed_ms() -> int:
    """How long the running operation has taken so far.

    Raises RuntimeError when no operation is running: a duration it cannot measure is a
    wiring fault, never a 0 in the log.
    """
    op = current_op.get()
    if op is None:
        raise RuntimeError("no operation is running to take a duration from")
    return op.elapsed_ms()


@contextmanager
def operation(
    name: str,
    actor: str | None = None,
    *,
    logger: logging.Logger | None = None,
    slow_seconds: float | None = None,
    refusal_budget: str | None = None,
    **fields: object,
) -> Iterator[Op]:
    """Log `{name} start`, run the block, then `{name} end outcome=... duration_ms=N`.

    The end line is written whatever the block does: an exception ends it failed with its
    error_type (stopped for Ctrl+C) and goes on up. actor, when given, marks every line of the
    block. Over slow_seconds the end line is a WARNING with slow=true. refusal_budget is for
    work anyone can ask for without a credential: no start line (fields go on the end line),
    and a refused end line spends that warning budget, so a flood of refusals cannot fill the
    log.
    """
    logger = logger or log
    op = Op(name)
    event = name.replace("%", "%%")
    with bound(op, actor):
        if refusal_budget is None:
            names, values = fields_text(fields)
            logger.info(event + " start" + names, *values)
        else:
            op.set(**fields)
        try:
            yield op
        except KeyboardInterrupt:
            op.stopped("interrupted")
            raise
        except BaseException as error:
            if op.outcome == "success":
                op.outcome = "failed"
                op.fields.setdefault("error_type", type(error).__name__)
            raise
        finally:
            duration_ms = op.elapsed_ms()
            slow = slow_seconds is not None and duration_ms > slow_seconds * 1000
            end = {"outcome": op.outcome, "duration_ms": duration_ms, **op.fields}
            if slow:
                end["slow"] = "true"
            names, values = fields_text(end)
            if refusal_budget is not None and op.outcome == "refused":
                budgeted(logger, refusal_budget, event + " end" + names, *values)
            else:
                logger.log(
                    logging.WARNING if slow or op.outcome == "failed" else logging.INFO,
                    event + " end" + names,
                    *values,
                )
