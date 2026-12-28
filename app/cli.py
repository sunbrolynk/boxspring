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
from collections.abc import Iterator, Sequence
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
from app.main import create_app
from app.services.library.archive import archive_gallery
from app.services.nhentai.client import ImageClient, NhentaiClient
from app.services.nhentai.gallery import fetch_gallery
from app.services.nhentai.validation import parse_gallery_id
from app.services.runs.execute import (
    RunOutcome,
    RunResult,
    Tools,
    crashed,
    execute,
    log_run_done,
    log_run_start,
)
from app.services.runs.spec import RunSpec
from app.services.runs.store import create_run, recover_runs
from app.services.settings import SettingsService

log = logging.getLogger("app.cli")

EXIT_SETUP = RunOutcome.SETUP_FAILED.exit_code
LOOPBACK_HOSTS = ("127.0.0.1", "::1", "localhost")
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


def _setup_failed(
    spec: RunSpec | None,
    event: str,
    error: BaseException,
    outcome: RunOutcome = RunOutcome.SETUP_FAILED,
    *,
    announced: bool = False,
) -> int:
    """End a run or the server that never got going, with its one start and one end line.

    A run logs its start only here, so a run that does start logs it in its own run log.
    The server's start is logged once its log file is open; announced says it was.
    """
    if spec is None:
        if not announced:
            _log_server_start()
        log_failure(log, "server start failed", error)
    else:
        log_run_start(spec.kind)
        log_failure(log, event, error)
        log_run_done(spec.kind, RunResult(outcome=outcome, error=str(error)))
    return outcome.exit_code


def _run(spec: RunSpec, engine: Engine, settings: Settings) -> int:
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
        result = execute(spec, settings, engine=engine, client=client, run_id=run_id, tools=tools)
    if result.completed:
        print(_summary(spec.kind, result))
    return result.outcome.exit_code


def _command(spec: RunSpec, loaded: Settings) -> int:
    """_run, under the instance lock for a download, with the ways setup can end."""
    kind = spec.kind
    try:
        with _open_store(loaded, lock=kind == "download") as (engine, service):
            return _run(spec, engine, service.current)
    except SETUP_ERRORS as error:
        return _setup_failed(spec, f"{kind} run stopped", error)
    except KeyboardInterrupt as error:
        return _setup_failed(spec, f"{kind} run stopped", error, RunOutcome.CANCELLED)
    except Exception as error:
        log_run_start(kind)
        message = crashed(kind, error)
        log_run_done(kind, RunResult(outcome=RunOutcome.CRASHED, error=message))
        return RunOutcome.CRASHED.exit_code


def _log_server_start() -> None:
    log.info("server start version=%s", __version__)


def _bind(loaded: Settings) -> socket.socket:
    """The listening socket, bound before the app starts so a taken port is a setup error."""
    family = socket.AF_INET6 if loaded.host == "::1" else socket.AF_INET
    return socket.create_server((loaded.host, loaded.port), family=family)


def _serve(loaded: Settings) -> int:
    """Run the API server until it is stopped, holding the instance lock throughout."""
    _log_server_start()
    try:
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
    except SETUP_ERRORS as error:
        return _setup_failed(None, "", error, announced=True)
    except KeyboardInterrupt as error:
        return _setup_failed(None, "", error, RunOutcome.CANCELLED, announced=True)
    if not server.started:
        start_error = getattr(app.state, "start_error", None) or RuntimeError("app did not start")
        return _setup_failed(None, "", start_error, RunOutcome.CRASHED, announced=True)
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
        return _setup_failed(spec, "settings invalid", error)
    try:
        configure_logging(loaded.debug, loaded.log_path)
    except OSError as error:
        return _setup_failed(spec, "log folder not writable", error)
    if spec is None:
        return _serve(loaded)
    return _command(spec, loaded)


if __name__ == "__main__":
    sys.exit(main())
