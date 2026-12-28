"""Server test harness: settings under one folder, a fake nhentai and the app under TestClient."""

# Standard library
import logging
import sqlite3
import threading
import warnings
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Third party
import httpx
from fastapi import FastAPI
from sqlalchemy import Engine

# Starlette 1.x warns that its TestClient will want httpx2; the requirements pin httpx.
with warnings.catch_warnings():
    warnings.simplefilter("ignore")
    from fastapi.testclient import TestClient

__all__ = ["TestClient"]

# Internal
from app.core.config import SecretStr, Settings, load_settings
from app.db.adopt import prepare_database
from app.main import create_app
from app.services.nhentai.client import ImageClient, NhentaiClient, Pacer
from app.services.runtime import Runtime
from app.services.settings import SettingsService
from tests.conftest import FakeCdn, FakeClock, json_response, load_json

GALLERIES = (300000, 500000, 698330)
CDN_SERVERS = ["https://i1.nhentai.net"]
RUN_ROW = (
    "INSERT INTO app_run (trigger, kind, status, options_json, source_json, ids_total, saved, "
    "skipped, not_found, failed, truncated, queued_at, started_at, finished_at, error) "
    "VALUES (?, ?, ?, ?, ?, 0, 0, 0, 0, 0, 0, ?, ?, ?, ?)"
)


def settings_for(root: Path, **values: str) -> Settings:
    """Settings with every path under root, as the environment would give them."""
    env = {
        "DATABASE_PATH": str(root / "db" / "db.sqlite"),
        "LIBRARY_PATH": str(root / "library"),
        "LOG_PATH": str(root / "log"),
        "DONTDOWNLOADME_FILEPATH": str(root / "config" / "dontdownloadme.txt"),
        "DOWNLOADME_FILEPATH": str(root / "config" / "downloadme.txt"),
        **values,
    }
    return load_settings(env, root / "absent.toml")


class Nhentai:
    """A fake nhentai API: the saved galleries, one image server, GET /user and a search."""

    def __init__(self) -> None:
        self.galleries: dict[int, Any] = {
            gid: load_json(f"gallery-{gid}.json") for gid in GALLERIES
        }
        self.user: Callable[[], httpx.Response] = lambda: json_response({"id": 1})
        self.search: list[int] = []
        self.search_pages = 1
        # Called with each request's path before it is answered, for tests that act mid-run.
        self.on_request: Callable[[str], None] = lambda _path: None
        self.requests: list[httpx.Request] = []
        self._lock = threading.Lock()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        with self._lock:
            self.requests.append(request)
        path = request.url.path.removeprefix("/api/v2/")
        self.on_request(path)
        if path == "cdn":
            return json_response({"image_servers": CDN_SERVERS})
        if path == "user":
            return self.user()
        if path == "search":
            found = [{"id": i} for i in self.search]
            return json_response({"result": found, "num_pages": self.search_pages})
        gallery_id = int(path.rsplit("/", 1)[1])
        if gallery_id not in self.galleries:
            return json_response({"error": "Gallery not found"}, 404)
        return json_response(self.galleries[gallery_id])

    @property
    def paths(self) -> list[str]:
        with self._lock:
            return [r.url.path.removeprefix("/api/v2/") for r in self.requests]


def client_factory(api: Nhentai, clock: FakeClock) -> Callable[[SecretStr | None, Pacer], Any]:
    """Build API clients the way the server does, every request going to api."""
    built: list[NhentaiClient] = []

    def build(key: SecretStr | None, pacer: Pacer) -> NhentaiClient:
        client = NhentaiClient(
            key, pacer=pacer, transport=httpx.MockTransport(api), clock=clock, sleep=clock.sleep
        )
        built.append(client)
        return client

    build.built = built  # type: ignore[attr-defined]
    return build


@dataclass
class Server:
    """A started app and what it was built from."""

    app: FastAPI
    http: TestClient
    engine: Engine
    settings: Settings
    api: Nhentai
    cdn: FakeCdn
    clock: FakeClock
    root: Path
    built: list[NhentaiClient] = field(default_factory=list)

    @property
    def runtime(self) -> Runtime:
        runtime: Runtime = self.app.state.runtime
        return runtime

    def sql(self, statement: str, *args: object) -> list[tuple[Any, ...]]:
        with closing(sqlite3.connect(self.settings.database_path)) as connection, connection:
            return connection.execute(statement, args).fetchall()

    def add_run(
        self,
        status: str,
        *,
        kind: str = "download",
        options: str = '{"overrides": {}, "effective": {}}',
        source: str = '{"ids": [300000]}',
        finished_at: str | None = None,
        queued_at: str = "2026-12-26T00:00:00+00:00",
    ) -> int:
        """A run row written straight into the table, as an older process or a hand edit would."""
        with closing(sqlite3.connect(self.settings.database_path)) as connection, connection:
            cursor = connection.execute(
                RUN_ROW,
                ("api", kind, status, options, source, queued_at, None, finished_at, None),
            )
        assert cursor.lastrowid is not None
        return cursor.lastrowid


@contextmanager
def serve(
    root: Path,
    clock: FakeClock,
    *,
    env: dict[str, str] | None = None,
    api: Nhentai | None = None,
    cdn: FakeCdn | None = None,
    access_log: bool = False,
    **values: str,
) -> Iterator[Server]:
    """The app under TestClient with its worker not started; drive runtime.worker.run_next()."""
    env = env or {}
    loaded = settings_for(root, ACCESS_LOG=str(access_log).lower(), **env, **values)
    engine = prepare_database(loaded.database_path)
    service = SettingsService(engine, env=env)
    service.load(loaded)
    api = api or Nhentai()
    cdn = cdn or FakeCdn()
    factory = client_factory(api, clock)
    images = ImageClient(5, transport=httpx.MockTransport(cdn), clock=clock)
    app = create_app(
        engine=engine,
        settings=service,
        client_factory=factory,
        images=images,
        clock=clock,
        sleep=clock.sleep,
        start_worker=False,
    )
    try:
        # The app answers only to this computer's own names.
        with TestClient(app, base_url="http://127.0.0.1") as http:
            yield Server(
                app,
                http,
                engine,
                loaded,
                api,
                cdn,
                clock,
                root,
                factory.built,  # type: ignore[attr-defined]
            )
    finally:
        engine.dispose()


@contextmanager
def restored_logging() -> Iterator[None]:
    """Put the root logger back as it was, closing any handler added meanwhile."""
    root = logging.getLogger()
    saved = (root.level, root.handlers[:])
    libraries = {name: logging.getLogger(name).level for name in ("httpx", "httpcore")}
    try:
        yield
    finally:
        for handler in root.handlers:
            if handler not in saved[1]:
                handler.close()
        root.setLevel(saved[0])
        root.handlers[:] = saved[1]
        for name, level in libraries.items():
            logging.getLogger(name).setLevel(level)
