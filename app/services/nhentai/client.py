"""The only door to the network: every nhentai API call goes through NhentaiClient,
every image download through ImageClient.

NhentaiClient owns the base URL, the User-Agent, the optional API key header, the bounded
429 backoff and the response size cap; its Pacer, one per process, spaces every API request
and holds the shared cooldown, block and key states. ImageClient is a
separate connection pool without the key, so it never reaches the image hosts. Errors
carry the status and path only, never the request, its headers or the key.
"""

# Standard library
import enum
import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable, Mapping
from http.cookiejar import CookieJar, DefaultCookiePolicy
from pathlib import Path
from types import TracebackType
from typing import Any, Self
from urllib.parse import urlsplit

# Third party
import httpx

# Internal
from app import __version__
from app.core.config import SecretStr
from app.core.files import remove_regular
from app.core.logging import log_failure
from app.core.validation import parse_decimal
from app.services.nhentai.validation import MAX_DIGITS

log = logging.getLogger(__name__)

BASE_URL = "https://nhentai.net/api/v2/"
USER_AGENT = f"nhentai-archivist/{__version__} (+https://github.com/sunbrolynk/nhentai-archivist)"
MAX_BODY_BYTES = 5 * 1024 * 1024
TIMEOUT = httpx.Timeout(30.0, connect=10.0)
RATE_LIMIT_BACKOFF = (15.0, 30.0, 60.0)
RETRY_AFTER_MAX = 300.0
BLOCKED_SECONDS = 30 * 60
SERVER_ERROR_BACKOFF = (5.0, 15.0)

DEFAULT_IMAGE_SERVER = "https://i.nhentai.net"
IMAGE_HOST = re.compile(r"[a-z0-9-]+\.nhentai\.net")
MAX_IMAGE_BYTES = 32 * 1024 * 1024
IMAGE_DEADLINE = 120.0
IMAGE_BACKOFF_DEFAULT = 5.0
IMAGE_BACKOFF_MAX = 60.0
HEADER_BYTES = 12


class Endpoint(enum.Enum):
    """API endpoints; search has its own rate limit, everything else shares gallery's."""

    SEARCH = "search"
    GALLERY = "gallery"
    CDN = "cdn"


# Requests per minute: the last limits nhentai documented, anonymous and with a key.
RATE_LIMITS: dict[bool, dict[Endpoint, int]] = {
    False: {Endpoint.SEARCH: 10, Endpoint.GALLERY: 20},
    True: {Endpoint.SEARCH: 20, Endpoint.GALLERY: 45},
}


class KeyState(enum.Enum):
    """What nhentai said about the API key; keyed rates apply only once it is VALID."""

    NONE = "none"
    UNVERIFIED = "unverified"
    VALID = "valid"
    REJECTED = "rejected"


class NhentaiError(Exception):
    """A call to the nhentai API failed."""


class ApiKeyError(NhentaiError):
    """nhentai refused the call for lack of a valid API key; no later call will succeed."""


class RateLimitedError(NhentaiError):
    """nhentai kept answering 429 after the whole backoff budget was spent."""


class BlockedError(NhentaiError):
    """A 401/403 that is not an API answer, such as a bot-protection page; keys will not help."""


class ApiResponseError(NhentaiError):
    """The response was not a usable JSON answer (status, redirect, type or size)."""


class ApiUnavailableError(NhentaiError):
    """Server errors or transport failures outlasted the retry budget."""


class PacingWaitError(NhentaiError):
    """The next request slot is further away than the caller agreed to wait."""

    def __init__(self, message: str, retry_after: float) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class ImageError(NhentaiError):
    """One image download from one server failed; nothing was left under the page name.

    retry_after is set for 429 and 5xx answers: the seconds to wait before the next try.
    """

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class ImageNotFoundError(ImageError):
    """The image server answered 404; the servers mirror each other, so it is gone everywhere."""


def is_image_server(url: object) -> bool:
    """True for an https origin on an nhentai.net subdomain, with nothing else in the URL."""
    # urlsplit drops tab, CR and LF silently and keeps an empty "?" or "#" as nothing.
    if not isinstance(url, str) or len(url) > 255 or url.endswith(("?", "#")):
        return False
    if not all("!" <= char <= "~" for char in url):
        return False
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and IMAGE_HOST.fullmatch(parts.hostname or "") is not None
        and parts.username is None
        and parts.password is None
        and port in (None, 443)
        and parts.path in ("", "/")
        and not parts.query
        and not parts.fragment
    )


def image_servers(data: object) -> list[str]:
    """The valid image servers from a GET cdn answer; invalid entries are dropped with a warning."""
    entries = data.get("image_servers") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise ApiResponseError("cdn: not a cdn answer")
    servers: list[str] = []
    for entry in entries:
        if is_image_server(entry):
            servers.append(entry.rstrip("/"))
        else:
            log.warning("image server dropped, not an https nhentai.net host entry=%.80r", entry)
    if not servers:
        raise ApiResponseError("cdn: no usable image servers")
    return servers


def _retry_after(response: httpx.Response) -> float:
    """Retry-After in seconds, capped; the default when absent, an HTTP date or over 10 digits."""
    seconds = parse_decimal(response.headers.get("Retry-After", ""), max_digits=MAX_DIGITS)
    return min(IMAGE_BACKOFF_DEFAULT if seconds is None else seconds, IMAGE_BACKOFF_MAX)


def _api_retry_after(response: httpx.Response, default: float) -> float:
    """The API's Retry-After in seconds, capped at RETRY_AFTER_MAX; default when unusable."""
    seconds = parse_decimal(response.headers.get("Retry-After", ""), max_digits=MAX_DIGITS)
    return default if seconds is None else min(seconds, RETRY_AFTER_MAX)


def _content_length(response: httpx.Response, url: str) -> int:
    length = parse_decimal(response.headers.get("Content-Length", ""), max_digits=MAX_DIGITS)
    if length is None:
        raise ImageError(f"{url}: no Content-Length")
    if not 0 < length <= MAX_IMAGE_BYTES:
        raise ImageError(f"{url}: Content-Length {length} outside 1..{MAX_IMAGE_BYTES}")
    return length


def _error_detail(body: bytes) -> str:
    """The API's own `error` (or 422 `detail`) text, shortened, or nothing."""
    try:
        data = json.loads(body)
        message = data.get("error") or data.get("detail")
    except (ValueError, RecursionError, AttributeError):
        return ""
    return f": {str(message)[:200]!r}" if message else ""


def _is_json(response: httpx.Response) -> bool:
    content_type: str = response.headers.get("Content-Type", "")
    return content_type.split(";")[0].strip().lower() == "application/json"


class Pacer:
    """Request slots per rate bucket, shared by every API caller in the process.

    A caller reserves the next free slot under the lock and sleeps outside it, so two threads
    are always one interval apart. A 429 sets a cooldown every bucket waits for; a block stops
    every request for BLOCKED_SECONDS.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._next_free: dict[Endpoint, float] = {}
        self.cooldown_until = 0.0
        self.blocked_until = 0.0
        self.key_state = KeyState.NONE

    def acquire(self, endpoint: Endpoint, keyed: bool, max_wait: float | None = None) -> None:
        """Wait for endpoint's next slot; PacingWaitError instead when it is over max_wait away."""
        bucket = Endpoint.SEARCH if endpoint is Endpoint.SEARCH else Endpoint.GALLERY
        with self._lock:
            now = self._clock()
            if now < self.blocked_until:
                raise BlockedError(
                    f"{endpoint.value}: requests paused for {self.blocked_until - now:.0f}s "
                    "after nhentai's protection blocked one"
                )
            slot = max(now, self._next_free.get(bucket, now), self.cooldown_until)
            wait = slot - now
            if max_wait is not None and wait > max_wait:
                raise PacingWaitError(f"{endpoint.value}: next request in {wait:.0f}s", wait)
            self._next_free[bucket] = slot + 60.0 / RATE_LIMITS[keyed][bucket]
        if wait > 0:
            log.debug("pacing endpoint=%s wait=%.2fs", endpoint.value, wait)
            self._sleep(wait)

    def cool_down(self, seconds: float) -> None:
        """Hold every bucket until seconds from now, or longer if already held."""
        with self._lock:
            self.cooldown_until = max(self.cooldown_until, self._clock() + seconds)

    def block(self) -> None:
        with self._lock:
            self.blocked_until = self._clock() + BLOCKED_SECONDS
        log.warning("requests paused after a block wait=%ds", BLOCKED_SECONDS)


class NhentaiClient:
    """Paced JSON GETs against the nhentai v2 API."""

    def __init__(
        self,
        api_key: SecretStr | None = None,
        *,
        pacer: Pacer | None = None,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if api_key is not None:
            headers["Authorization"] = f"Key {api_key.get_secret_value()}"
        self._has_key = api_key is not None
        self.pacer = pacer or Pacer(clock=clock, sleep=sleep)
        self._sleep = sleep
        self._http = httpx.Client(
            base_url=BASE_URL,
            headers=headers,
            timeout=TIMEOUT,
            follow_redirects=False,
            cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=[])),
            transport=transport,
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    def _send(
        self,
        endpoint: Endpoint,
        path: str,
        params: Mapping[str, str | int] | None,
        max_wait: float | None = None,
    ) -> tuple[httpx.Response, bytes]:
        """One paced GET; the body is read up to the cap and no further."""
        self.pacer.acquire(
            endpoint, self._has_key and self.pacer.key_state is KeyState.VALID, max_wait
        )
        with self._http.stream("GET", path, params=params) as response:
            body = bytearray()
            for chunk in response.iter_bytes():
                body += chunk
                if len(body) > MAX_BODY_BYTES:
                    raise ApiResponseError(f"{path}: response larger than {MAX_BODY_BYTES} bytes")
        return response, bytes(body)

    def image_servers(self) -> list[str]:
        """The CDN image servers, validated; fails when none is usable."""
        log.info("image servers fetch start")
        try:
            servers = image_servers(self.get_json(Endpoint.CDN, "cdn"))
        except NhentaiError as error:
            log_failure(log, "image servers failed", error)
            raise
        log.info("image servers fetch done servers=%d", len(servers))
        return servers

    def check_key(self, max_wait: float | None = None) -> KeyState:
        """Ask GET /user whether the key works and record the answer on the pacer.

        200 is VALID, a JSON 401/403 REJECTED, anything else UNVERIFIED (also a slot further
        away than max_wait); no key is NONE.
        """
        if not self._has_key:
            state = KeyState.NONE
        else:
            log.info("api key check start")
            try:
                response, _body = self._send(Endpoint.GALLERY, "user", None, max_wait)
            except (httpx.HTTPError, NhentaiError) as error:
                log_failure(log, "api key check failed", error, level=logging.WARNING)
                state = KeyState.UNVERIFIED
            else:
                if response.status_code == 200:
                    state = KeyState.VALID
                elif response.status_code in (401, 403) and _is_json(response):
                    state = KeyState.REJECTED
                else:
                    state = KeyState.UNVERIFIED
        self.pacer.key_state = state
        log.info("api key check done state=%s", state.value)
        return state

    def get_json(
        self,
        endpoint: Endpoint,
        path: str,
        params: Mapping[str, str | int] | None = None,
    ) -> Any | None:
        """GET path and return its parsed JSON, or None on 404."""
        rate_limited = 0
        backed_off = 0.0
        failures = 0
        while True:
            try:
                response, body = self._send(endpoint, path, params)
            except httpx.DecodingError:
                # from None keeps the httpx error and its request headers out of printed tracebacks.
                raise ApiResponseError(f"{path}: response body could not be decoded") from None
            except httpx.TransportError as error:
                status = f"transport error {type(error).__name__}"
            else:
                status = str(response.status_code)
                if response.status_code == 200:
                    return self._parse(path, response, body)
                if response.status_code == 404:
                    return None
                if response.status_code in (401, 403):
                    if not _is_json(response):
                        self.pacer.block()
                        raise BlockedError(
                            f"{path}: blocked by nhentai's protection (status {status})"
                        )
                    if self._has_key:
                        self.pacer.key_state = KeyState.REJECTED
                    raise ApiKeyError(self._key_message(path, response, body))
                if response.status_code == 429:
                    if rate_limited == len(RATE_LIMIT_BACKOFF):
                        raise RateLimitedError(
                            f"{path}: nhentai still answered 429 after backing off "
                            f"{backed_off:.0f}s; try again later"
                        )
                    delay = _api_retry_after(response, RATE_LIMIT_BACKOFF[rate_limited])
                    rate_limited += 1
                    backed_off += delay
                    log.warning("rate limited path=%s retry_in=%.0fs", path, delay)
                    self.pacer.cool_down(delay)
                    continue
                if response.status_code < 500:
                    raise ApiResponseError(f"{path}: unexpected HTTP {status}{_error_detail(body)}")
            if failures == len(SERVER_ERROR_BACKOFF):
                raise ApiUnavailableError(f"{path}: {status}, gave up after {failures + 1} tries")
            delay = SERVER_ERROR_BACKOFF[failures]
            failures += 1
            log.warning("request failed path=%s status=%s retry_in=%.0fs", path, status, delay)
            self._sleep(delay)

    def _key_message(self, path: str, response: httpx.Response, body: bytes) -> str:
        detail = _error_detail(body)
        if self._has_key:
            return (
                f"API key rejected: nhentai answered HTTP {response.status_code} for {path}"
                f"{detail}. Check NHENTAI_API_KEY."
            )
        return (
            f"API key required: nhentai answered HTTP {response.status_code} for {path}"
            f"{detail}. Add NHENTAI_API_KEY to the settings."
        )

    @staticmethod
    def _parse(path: str, response: httpx.Response, body: bytes) -> Any:
        if not _is_json(response):
            content_type = response.headers.get("Content-Type", "")
            raise ApiResponseError(f"{path}: expected JSON, got {content_type[:50]!r}")
        try:
            return json.loads(body)
        except (ValueError, RecursionError):
            raise ApiResponseError(f"{path}: response is not valid JSON") from None


class ImageClient:
    """Streamed image downloads to files, safe to share between worker threads.

    No Authorization header, no base URL and no redirects: every URL is checked against
    the image host rule before it is requested.
    """

    def __init__(
        self,
        workers: int,
        *,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._clock = clock
        self._http = httpx.Client(
            # identity: Content-Length must count the image bytes, and nothing gets decompressed.
            headers={"User-Agent": USER_AGENT, "Accept": "image/*", "Accept-Encoding": "identity"},
            timeout=TIMEOUT,
            follow_redirects=False,
            cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=[])),
            limits=httpx.Limits(max_connections=workers, max_keepalive_connections=workers),
            transport=transport,
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    def download(
        self, server: str, path: str, dest: Path, header_ok: Callable[[bytes], bool]
    ) -> int:
        """Stream server + path into dest through dest.part and return the size.

        dest appears only once the whole body arrived, matched Content-Length and
        passed header_ok on its first bytes; on any failure the .part file is removed.
        """
        if not (is_image_server(server) and path.startswith("/")):
            raise ValueError("not an image server URL")
        url = server + path
        part = dest.with_name(dest.name + ".part")
        remove_regular(part)
        try:
            size = self._stream(url, part, header_ok)
            os.replace(part, dest)
        except (httpx.HTTPError, httpx.InvalidURL) as error:
            part.unlink(missing_ok=True)
            # from None keeps the httpx error and its request out of printed tracebacks.
            raise ImageError(f"{url}: transport error {type(error).__name__}") from None
        except BaseException:
            part.unlink(missing_ok=True)
            raise
        return size

    def _stream(self, url: str, part: Path, header_ok: Callable[[bytes], bool]) -> int:
        deadline = self._clock() + IMAGE_DEADLINE
        with self._http.stream("GET", url) as response:
            status = response.status_code
            if status == 404:
                raise ImageNotFoundError(f"{url}: HTTP 404")
            if status == 429 or status >= 500:
                raise ImageError(f"{url}: HTTP {status}", retry_after=_retry_after(response))
            if status != 200:
                raise ImageError(f"{url}: HTTP {status}")
            length = _content_length(response, url)
            log.debug(
                "image response url=%s length=%d content_type=%.50r",
                url,
                length,
                response.headers.get("Content-Type", ""),
            )
            written = 0
            head = b""
            with part.open("xb") as file:
                for chunk in response.iter_bytes():
                    written += len(chunk)
                    if written > length:
                        raise ImageError(f"{url}: body longer than Content-Length {length}")
                    if self._clock() > deadline:
                        raise ImageError(f"{url}: took longer than {IMAGE_DEADLINE:.0f}s")
                    if len(head) < HEADER_BYTES:
                        head += chunk[: HEADER_BYTES - len(head)]
                    file.write(chunk)
                if written != length:
                    raise ImageError(f"{url}: got {written} of {length} bytes")
                if not header_ok(head):
                    raise ImageError(f"{url}: content is not the expected image type")
                file.flush()
                os.fsync(file.fileno())
        return written
