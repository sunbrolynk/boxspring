"""Failed login and setup attempts, counted in memory per client address and per typed username.

An address gets MAX_IP_FAILURES failures a minute. A username, whether or not an account has
it, gets FREE_USER_FAILURES in a row, then has to wait a delay that doubles from 1 second up to
15 minutes after each further failure; it is never locked out for good. A success clears both.
Nothing here sleeps: a refusal says how long to wait.
"""

# Standard library
import logging
import math
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass, field

# Internal
from app.services.auth.errors import ThrottledError

log = logging.getLogger("app.auth")

MAX_IP_FAILURES = 10
IP_WINDOW_SECONDS = 60.0
FREE_USER_FAILURES = 5
MAX_USER_DELAY_SECONDS = 15 * 60.0
MAX_KEYS = 10_000


@dataclass
class _Record:
    failures: deque[float] = field(default_factory=deque)
    streak: int = 0
    blocked_until: float = 0.0
    logged_until: float = 0.0


class Throttle:
    """Thread-safe; keys past MAX_KEYS drop the least recently failed.

    Only a failure adds or refreshes a key, so a client cycling through usernames pushes out
    its own username keys, never the address key every one of its failures refreshes.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._records: OrderedDict[tuple[str, str], _Record] = OrderedDict()

    def _record(self, key: tuple[str, str]) -> _Record:
        record = self._records.get(key)
        if record is None:
            record = self._records[key] = _Record()
            if len(self._records) > MAX_KEYS:
                self._records.popitem(last=False)
        self._records.move_to_end(key)
        return record

    def check(self, ip: str, username: str | None = None) -> None:
        """Raise ThrottledError when ip or username must wait; call before any hashing."""
        now = self._clock()
        with self._lock:
            waits: list[tuple[str, float, _Record]] = []
            ip_record = self._records.get(("ip", ip))
            if ip_record is not None:
                while ip_record.failures and ip_record.failures[0] <= now - IP_WINDOW_SECONDS:
                    ip_record.failures.popleft()
                if len(ip_record.failures) >= MAX_IP_FAILURES:
                    waits.append(("ip", ip_record.failures[0] + IP_WINDOW_SECONDS, ip_record))
            user_record = None if username is None else self._records.get(("user", username))
            if user_record is not None and user_record.blocked_until > now:
                waits.append(("username", user_record.blocked_until, user_record))
            if not waits:
                return
            reason, until, record = max(waits, key=lambda wait: wait[1])
            retry_after = max(1, math.ceil(until - now))
            # One line per waiting period, never one per refused attempt.
            if record.logged_until < until:
                record.logged_until = until
                log.warning(
                    "auth attempts throttled reason=%s ip=%s retry_after=%d",
                    reason,
                    ip,
                    retry_after,
                )
        raise ThrottledError(retry_after)

    def failed(self, ip: str, username: str | None = None) -> None:
        now = self._clock()
        with self._lock:
            self._record(("ip", ip)).failures.append(now)
            if username is not None:
                record = self._record(("user", username))
                record.streak += 1
                if record.streak >= FREE_USER_FAILURES:
                    # The exponent stops at 16, past the cap, so a long streak cannot overflow.
                    delay = 2.0 ** min(record.streak - FREE_USER_FAILURES, 16)
                    record.blocked_until = now + min(delay, MAX_USER_DELAY_SECONDS)

    def succeeded(self, ip: str, username: str | None = None) -> None:
        with self._lock:
            self._records.pop(("ip", ip), None)
            if username is not None:
                self._records.pop(("user", username), None)
