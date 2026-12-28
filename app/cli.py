"""Command line entry point.

    python -m app.cli metadata (--ids ID ... | --downloadme FILE | --tags TERM ...)
    python -m app.cli download (--ids ID ... | --downloadme FILE | --tags TERM ...)
    python -m app.cli serve

metadata fills the database with gallery metadata; download also builds each gallery's
cbz in the library, fetching metadata first when it is not in the database. Both print
how many galleries were saved, not found and failed (download also counts skipped,
those already in the library). serve runs the web API on HOST:PORT, this computer only for
now, until stopped with Ctrl+C. Exit codes:

    0  no gallery failed (a gallery nhentai does not have is not a failure),
       including a run with nothing to fetch
    1  any gallery failed, the run stopped early, or the search failed or was cut off
    2  a settings or database error, an id file or log folder that cannot be used,
       a download while another download or the server uses the same database, or
       for serve a HOST beyond this computer or a PORT already taken
    3  an unexpected error, including a server whose app failed to start
    130  stopped with Ctrl+C before it was done; queued page downloads are dropped

serve exits 0 when it is stopped, Ctrl+C included.
"""

# Standard library
import argparse
import logging
import socket
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from pathlib import Path

# Third party
import uvicorn
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

# Internal
from app import __version__
from app.core.config import ConfigError, Settings, load_settings
from app.core.instance import InstanceLockedError, instance_lock
from app.core.logging import configure_logging, log_failure, run_logging
from app.db.adopt import DatabaseError, prepare_database
from app.main import LOOPBACK_HOSTS, create_app
from app.services.library.archive import archive_gallery
from app.services.nhentai.client import ImageClient, NhentaiClient
from app.services.nhentai.gallery import fetch_gallery
from app.services.nhentai.validation import parse_gallery_id
from app.services.runs.execute import (
    RunOutcome,
    RunResult,
    Tools,
    crashed,
    end_run,
    execute,
    log_run_start,
)
from app.services.runs.spec import RunSpec
from app.services.runs.store import create_run, recover_runs
from app.services.settings import SettingsService

log = logging.getLogger("app.cli")

EXIT_SETUP = RunOutcome.SETUP_FAILED.exit_code
# Everything opening the database and its settings can fail with; each one exits 2.
SETUP_ERRORS = (InstanceLockedError, DatabaseError, ConfigError, SQLAlchemyError, OSError)


def _gallery_id(text: str) -> int:
    gallery_id = parse_gallery_id(text)
    if gallery_id is None:
        raise argparse.ArgumentTypeError("a gallery id is a positive whole number")
    return gallery_id


def _spec(args: argparse.Namespace) -> RunSpec:
    return RunSpec(
        args.command,
        ids=tuple(args.ids) if args.ids else None,
        id_file=args.downloadme,
        tags=tuple(args.tags) if args.tags else None,
    )


def _summary(command: str, result: RunResult) -> str:
    counts = result.counts
    skipped = f", skipped {counts['skipped']}" if command == "download" else ""
    return (
        f"saved {counts['saved']}{skipped}, not found {counts['not found']}, "
        f"failed {counts['failed']}"
        + ("" if result.ids else " (nothing to fetch)")
        + (" (search cut off)" if result.truncated else "")
    )


@contextmanager
def _open_store(loaded: Settings, *, lock: bool) -> Iterator[tuple[Engine, SettingsService]]:
    """The instance lock when asked, the prepared database and its stored settings.

    Raises one of SETUP_ERRORS; the engine is disposed and the lock released on the way out.
    """
    with ExitStack() as stack:
        if lock:
            stack.enter_context(instance_lock(loaded.database_path))
        engine = prepare_database(loaded.database_path)
        stack.callback(engine.dispose)
        service = SettingsService(engine)
        service.load(loaded)
        yield engine, service


def _run_failed(spec: RunSpec, event: str, error: BaseException, outcome: RunOutcome) -> int:
    """End a run that never got going, with its one start and one end line.

    A run logs its start only here or in execute, so a run that does start logs it in its own
    run log.
    """
    log_run_start(spec.kind)
    if outcome is RunOutcome.CRASHED:
        message = crashed(spec.kind, error)
    else:
        log_failure(log, event, error)
        message = str(error)
    end_run(spec.kind, RunResult(outcome=outcome, error=message))
    return outcome.exit_code


def _server_failed(
    error: BaseException, outcome: RunOutcome, *, announced: bool = True, traceback: bool = False
) -> int:
    """End a server start with its one failure line; announced says the start line is out."""
    if not announced:
        _log_server_start()
    log_failure(log, "server start failed", error, exc_info=traceback)
    return outcome.exit_code


def _guarded[T](
    body: Callable[[], T], failed: Callable[[BaseException, RunOutcome], int]
) -> T | int:
    """body's answer, or failed's exit code for the way it failed: setup, Ctrl+C or a bug."""
    try:
        return body()
    except SETUP_ERRORS as error:
        return failed(error, RunOutcome.SETUP_FAILED)
    except KeyboardInterrupt as error:
        return failed(error, RunOutcome.CANCELLED)
    except Exception as error:
        return failed(error, RunOutcome.CRASHED)


def _run(spec: RunSpec, engine: Engine, settings: Settings) -> RunResult:
    """Execute the run on an open database.

    A download records itself in the run history; it holds the instance lock, so runs left
    running by a dead process are recovered first. A metadata run may share the database
    with the server, so it records nothing there.
    """
    with NhentaiClient(settings.nhentai_api_key) as client, ExitStack() as stack:
        # Keyed rates wait for GET /user to accept the key; an unchecked key risks 429s.
        client.check_key()
        run_id = None
        if spec.kind == "download":
            recover_runs(engine)
            run_id = create_run(engine, spec, settings, "cli")
            stack.enter_context(run_logging(run_id, settings.log_path))
        # The names are looked up here, so tests that replace them in this module apply.
        tools = Tools(fetch=fetch_gallery, archive=archive_gallery, image_client=ImageClient)
        return execute(spec, settings, engine=engine, client=client, run_id=run_id, tools=tools)


def _command(spec: RunSpec, loaded: Settings) -> int:
    """_run, under the instance lock for a download; the summary is printed after it."""

    def body() -> RunResult:
        with _open_store(loaded, lock=spec.kind == "download") as (engine, service):
            return _run(spec, engine, service.current)

    def failed(error: BaseException, outcome: RunOutcome) -> int:
        return _run_failed(spec, f"{spec.kind} run stopped", error, outcome)

    result = _guarded(body, failed)
    if isinstance(result, int):
        return result
    if result.completed:
        print(_summary(spec.kind, result))
    return result.outcome.exit_code


def _log_server_start() -> None:
    log.info("server start version=%s", __version__)


def _bind(loaded: Settings) -> socket.socket:
    """The listening socket, bound before the app starts so a taken port is a setup error."""
    family = socket.AF_INET6 if loaded.host == "::1" else socket.AF_INET
    return socket.create_server((loaded.host, loaded.port), family=family)


def _serve(loaded: Settings) -> int:
    """Run the API server until it is stopped, holding the instance lock throughout."""
    _log_server_start()

    def body() -> BaseException | None:
        """None once the server ran and stopped, else the reason its app did not start."""
        if loaded.host not in LOOPBACK_HOSTS:
            raise ConfigError(
                f"HOST={loaded.host} refused: the server has no login yet, so it only listens "
                "on this computer until logins arrive in the next update; use 127.0.0.1, ::1 "
                "or localhost"
            )
        with _open_store(loaded, lock=True) as (engine, service), _bind(loaded) as listener:
            app = create_app(engine=engine, settings=service)
            server = uvicorn.Server(
                uvicorn.Config(
                    app,
                    workers=1,
                    log_config=None,
                    access_log=False,
                    proxy_headers=False,
                    server_header=False,
                )
            )
            try:
                server.run(sockets=[listener])
            except (SystemExit, KeyboardInterrupt):
                # uvicorn exits when the app fails to start, and repeats Ctrl+C after its stop.
                pass
        if server.started:
            return None
        start_error: BaseException | None = getattr(app.state, "start_error", None)
        return start_error or RuntimeError("the app did not start")

    def failed(error: BaseException, outcome: RunOutcome) -> int:
        return _server_failed(error, outcome, traceback=outcome is RunOutcome.CRASHED)

    stopped = _guarded(body, failed)
    if isinstance(stopped, int):
        return stopped
    if stopped is not None:
        # The lifespan's traceback is already in the log through uvicorn.
        return _server_failed(stopped, RunOutcome.CRASHED)
    log.info("server stop")
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("metadata", "fetch gallery metadata into the database"),
        ("download", "download galleries into the cbz library"),
    ):
        source = commands.add_parser(name, help=help_text).add_mutually_exclusive_group(
            required=True
        )
        source.add_argument("--ids", nargs="+", type=_gallery_id, metavar="ID")
        source.add_argument(
            "--downloadme", type=Path, metavar="FILE", help="one gallery id per line"
        )
        source.add_argument(
            "--tags",
            nargs="+",
            metavar="TERM",
            help='for example "tag:ffm-threesome"',
        )
    commands.add_parser("serve", help="run the web API on this computer")
    return parser


def _early_failure(spec: RunSpec | None, event: str, error: BaseException) -> int:
    """A failure before the run or server could log its start: both lines are logged here."""
    if spec is None:
        return _server_failed(error, RunOutcome.SETUP_FAILED, announced=False)
    return _run_failed(spec, event, error, RunOutcome.SETUP_FAILED)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command line and return its exit code."""
    parser = _parser()
    args = parser.parse_args(argv)
    spec = None
    if args.command != "serve":
        try:
            spec = _spec(args)
        except ValueError as error:
            # The message names the rule, never the value given.
            parser.error(f"argument {'--tags' if args.tags else '--ids'}: {error}")
    configure_logging()
    try:
        loaded = load_settings()
    except ConfigError as error:
        return _early_failure(spec, "settings invalid", error)
    try:
        configure_logging(loaded.debug, loaded.log_path)
    except OSError as error:
        return _early_failure(spec, "log folder not writable", error)
    if spec is None:
        return _serve(loaded)
    return _command(spec, loaded)


if __name__ == "__main__":
    sys.exit(main())
