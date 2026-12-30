"""Shared fixtures: a fake clock, mocked nhentai and image clients, and the Rust baseline DB."""

# Standard library
import functools
import json
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

# Third party
import httpx
import pytest
from alembic import command

# Internal
from app.core.config import SecretStr
from app.core.logging import budget, handlers
from app.core.logging import format as log_format
from app.db.adopt import _alembic_config
from app.db.session import make_engine
from app.services.auth import passwords, second_factor, totp
from app.services.nhentai.client import ImageClient, NhentaiClient

FIXTURES = Path(__file__).resolve().parent / "fixtures"
BASELINE_DUMP = FIXTURES / "baseline" / "run1-ids-db-dump.sql"
API_KEY = "test-key-not-real"
# Synthetic page bodies: just the magic bytes each type needs, never real images.
MAGIC = {
    "jpg": b"\xff\xd8\xff\xe0\x00\x10JFIF",
    "png": b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR",
    "gif": b"GIF89a\x01\x00\x01\x00",
    "webp": b"RIFF\x24\x00\x00\x00WEBPVP8 ",
}


@pytest.fixture
def tokyo_time(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Local time 9 hours ahead of UTC, where reading a naive date as local shifts the day."""
    monkeypatch.setenv("TZ", "JST-9")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.fixture(autouse=True)
def fresh_warning_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each test starts with every warning kind's budget unspent."""
    monkeypatch.setattr(budget, "_budget", budget.WarningBudget())


@pytest.fixture(autouse=True)
def fresh_log_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """The zone, hidden values and rotation a settings load pushes into the logging core are
    put back after each test, so one test's TIMEZONE never shows in another's lines."""
    monkeypatch.setattr(log_format, "_zone", None)
    monkeypatch.setattr(log_format, "_known_values", None)
    monkeypatch.setattr(handlers, "_rotation", handlers._rotation)
    monkeypatch.setattr(handlers, "_server_handler", None)


@pytest.fixture(autouse=True)
def no_network(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Fail any test not marked network that sends a request through a real transport."""
    if request.node.get_closest_marker("network"):
        yield
        return
    attempts: list[str] = []

    def refuse(_transport: object, outgoing: httpx.Request) -> httpx.Response:
        attempts.append(outgoing.url.host)
        raise AssertionError(f"a test tried the real network: {outgoing.url.host}")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)
    yield
    assert attempts == [], f"real network requests attempted: {attempts}"


CHEAP_N_LOG2, CHEAP_PARALLELISM = 10, 1


@functools.cache
def _cheap_dummy_hash() -> str:
    return passwords.hash_password("no password matches this one 5d1c")


@pytest.fixture
def cheap_scrypt(monkeypatch: pytest.MonkeyPatch) -> None:
    """scrypt at n=2**10, p=1, for tests where the hash itself is not under test.

    The real parameters take about 0.3 s a hash; a stored hash at these counts as current.
    """
    monkeypatch.setattr(passwords, "N_LOG2", CHEAP_N_LOG2)
    monkeypatch.setattr(passwords, "PARALLELISM", CHEAP_PARALLELISM)
    monkeypatch.setattr(passwords, "dummy_hash", _cheap_dummy_hash)


# Base32 of the RFC 6238 seed: the only form new_secret writes, so decode_secret takes it.
SENTINEL_SEED = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
SEED_BYTES = b"12345678901234567890"
# Halfway through a step, so one step either side is a whole step away from the boundary.
AT = 1_800_000_015.0


def code(offset: int = 0, seed: str = SENTINEL_SEED) -> str:
    """The authenticator code for seed, offset steps from AT."""
    key = totp.decode_secret(seed)
    assert key is not None
    return totp.code_at(key, totp.step_at(AT) + offset)


@pytest.fixture
def wall(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin second_factor's wall clock at AT."""
    monkeypatch.setattr(second_factor, "wall_clock", lambda: AT)


def load_json(name: str) -> Any:
    return json.loads((FIXTURES / "nhentai" / name).read_text(encoding="utf-8"))


def json_response(data: object, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=data)


class FakeClock:
    """A monotonic clock that only moves when the code under test sleeps or a test ticks it."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


ClientFactory = Callable[..., NhentaiClient]


@pytest.fixture
def make_client(clock: FakeClock) -> ClientFactory:
    """Build a client whose every request goes to handler, never to the network."""

    def build(
        handler: Callable[[httpx.Request], httpx.Response], api_key: str | None = None
    ) -> NhentaiClient:
        return NhentaiClient(
            SecretStr(api_key) if api_key else None,
            transport=httpx.MockTransport(handler),
            clock=clock,
            sleep=clock.sleep,
        )

    return build


def build_rust_db(path: Path) -> Path:
    """The database file the Rust version left behind after baseline run 1."""
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(BASELINE_DUMP.read_text(encoding="utf-8"))
    return path


def build_db_behind(path: Path, kind: str) -> Path:
    """A database this build must change before use: the Rust one, or one an older version
    left at revision 0003."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if kind == "rust":
        return build_rust_db(path)
    upgrade(path, "0003")
    return path


def upgrade(path: Path, revision: str) -> None:
    engine = make_engine(path)
    try:
        with engine.begin() as connection:
            command.upgrade(_alembic_config(connection), revision)
    finally:
        engine.dispose()


BEHIND_KINDS = ("rust", "0003")


def rows(path: Path, sql: str) -> list[tuple[Any, ...]]:
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(sql).fetchall()


def schema(path: Path) -> list[tuple[Any, ...]]:
    return rows(path, "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY name")


IMAGE_ENDS = {
    "jpg": b"\xff\xd9",
    "png": b"\x00\x00\x00\x00IEND\xaeB`\x82",
    "gif": b";",
    "webp": b"",
}


def image_bytes(ext: str, tail: str = "") -> bytes:
    """A synthetic image whole by the checks a leftover page gets: header and format ending."""
    body = MAGIC[ext] + tail.encode() + IMAGE_ENDS[ext]
    if ext == "webp":
        body = body[:4] + (len(body) - 8).to_bytes(4, "little") + body[8:]
    return body


def image_response(
    body: bytes, status: int = 200, headers: dict[str, str] | None = None
) -> httpx.Response:
    return httpx.Response(
        status, headers={"Content-Length": str(len(body)), **(headers or {})}, content=body
    )


class FakeCdn:
    """Image hosts that serve a synthetic image for any page path unless told otherwise.

    script() queues one-off answers per full URL or per path; broken answers a status forever.
    """

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.scripted: dict[str, list[httpx.Response]] = {}
        self.broken: dict[str, int] = {}
        self._lock = threading.Lock()

    def script(self, key: str, *answers: httpx.Response) -> None:
        self.scripted.setdefault(key, []).extend(answers)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        with self._lock:
            self.requests.append(request)
            for key in (str(request.url), request.url.path):
                if self.scripted.get(key):
                    return self.scripted[key].pop(0)
                if key in self.broken:
                    return httpx.Response(self.broken[key], text="<html>nginx</html>")
        ext = request.url.path.rsplit(".", 1)[1]
        return image_response(image_bytes(ext, request.url.path))

    @property
    def urls(self) -> list[str]:
        return [str(request.url) for request in self.requests]


ImagesFactory = Callable[..., ImageClient]


@pytest.fixture
def make_images(clock: FakeClock) -> ImagesFactory:
    """Build an image client whose every request goes to handler, never to the network."""

    def build(handler: Callable[[httpx.Request], httpx.Response], workers: int = 5) -> ImageClient:
        return ImageClient(workers, transport=httpx.MockTransport(handler), clock=clock)

    return build
