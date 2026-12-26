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
    2  a settings or database error, an id file or log folder that cannot be used, or
       a download while another download or the server uses the same database
    3  an unexpected error; the log holds the traceback
    130  stopped with Ctrl+C; queued page downloads are dropped
"""

# Standard library
import argparse
import logging
import sys
from collections.abc import Sequence
from contextlib import ExitStack
from pathlib import Path

# Third party
import uvicorn
from sqlalchemy.exc import SQLAlchemyError

# Internal
from app.core.config import ConfigError, Settings, load_settings
from app.core.instance import InstanceLockedError, instance_lock
from app.core.logging import configure_logging, log_failure, run_logging
from app.core.text import encodes_as_utf8
from app.db.adopt import DatabaseError, prepare_database
from app.main import create_app
from app.services.library.archive import archive_gallery
from app.services.nhentai.client import ImageClient, NhentaiClient
from app.services.nhentai.gallery import fetch_gallery
from app.services.nhentai.validation import parse_gallery_id
from app.services.runs.execute import RunOutcome, RunResult, Tools, execute
from app.services.runs.spec import RunSpec
from app.services.runs.store import create_run, recover_runs
from app.services.settings import SettingsService

log = logging.getLogger("app.cli")

EXIT_SETUP = RunOutcome.SETUP_FAILED.exit_code
LOOPBACK_HOSTS = ("127.0.0.1", "::1", "localhost")


def _gallery_id(text: str) -> int:
    gallery_id = parse_gallery_id(text)
    if gallery_id is None:
        raise argparse.ArgumentTypeError("a gallery id is a positive whole number")
    return gallery_id


def _search_term(text: str) -> str:
    # ArgumentTypeError's message replaces argparse's default, which would echo the value.
    if not encodes_as_utf8(text):
        raise argparse.ArgumentTypeError("a search term holds bytes that are not valid UTF-8 text")
    return text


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


def _run(spec: RunSpec, loaded: Settings) -> int:
    """Open the database, read the stored settings and execute the run.

    A download records itself in the run history; it holds the instance lock, so runs left
    running by a dead process are recovered first. A metadata run may share the database
    with the server, so it records nothing there.
    """
    command = spec.kind
    try:
        engine = prepare_database(loaded.database_path)
    except DatabaseError as error:
        log_failure(log, f"{command} run stopped", error)
        return EXIT_SETUP
    try:
        try:
            settings = SettingsService(engine).load(loaded)
        except (ConfigError, SQLAlchemyError) as error:
            log_failure(log, "settings invalid", error)
            return EXIT_SETUP
        with NhentaiClient(settings.nhentai_api_key) as client, ExitStack() as stack:
            # Keyed rates wait for GET /user to accept the key; an unchecked key risks 429s.
            client.check_key()
            run_id = None
            if command == "download":
                recover_runs(engine)
                run_id = create_run(engine, spec, settings, "cli")
                stack.enter_context(run_logging(run_id, settings.log_path))
            # The names are looked up here, so tests that replace them in this module apply.
            tools = Tools(fetch=fetch_gallery, archive=archive_gallery, image_client=ImageClient)
            result = execute(
                spec, settings, engine=engine, client=client, run_id=run_id, tools=tools
            )
    finally:
        engine.dispose()
    if result.completed:
        print(_summary(command, result))
    return result.outcome.exit_code


def _command(spec: RunSpec, loaded: Settings) -> int:
    """_run under the instance lock for a download, with the ways setup can end."""
    try:
        with ExitStack() as stack:
            if spec.kind == "download":
                stack.enter_context(instance_lock(loaded.database_path))
            return _run(spec, loaded)
    except (InstanceLockedError, OSError) as error:
        log_failure(log, f"{spec.kind} run stopped", error)
        return EXIT_SETUP
    except KeyboardInterrupt as error:
        log_failure(log, f"{spec.kind} run stopped", error)
        return RunOutcome.CANCELLED.exit_code
    except Exception as error:
        log.exception("%s run stopped unexpectedly error_type=%s", spec.kind, type(error).__name__)
        return RunOutcome.CRASHED.exit_code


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
            type=_search_term,
            metavar="TERM",
            help='for example "tag:ffm-threesome"',
        )
    commands.add_parser("serve", help="run the web API on this computer")
    return parser


def _serve(loaded: Settings) -> int:
    """Run the API server until it is stopped, holding the instance lock throughout."""
    if loaded.host not in LOOPBACK_HOSTS:
        log.error(
            "HOST=%s refused: the server has no login yet, so it only listens on this computer "
            "until logins arrive in the next update; use 127.0.0.1, ::1 or localhost",
            loaded.host,
        )
        return EXIT_SETUP
    try:
        with instance_lock(loaded.database_path):
            engine = prepare_database(loaded.database_path)
            try:
                service = SettingsService(engine)
                try:
                    service.load(loaded)
                except (ConfigError, SQLAlchemyError) as error:
                    log_failure(log, "settings invalid", error)
                    return EXIT_SETUP
                uvicorn.run(
                    create_app(loaded=loaded, engine=engine, settings=service),
                    host=loaded.host,
                    port=loaded.port,
                    workers=1,
                    log_config=None,
                    access_log=False,
                    proxy_headers=False,
                    server_header=False,
                )
            finally:
                engine.dispose()
    except (InstanceLockedError, DatabaseError, OSError) as error:
        log_failure(log, "server start failed", error)
        return EXIT_SETUP
    except KeyboardInterrupt:
        return RunOutcome.CANCELLED.exit_code
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command line and return its exit code."""
    args = _parser().parse_args(argv)
    configure_logging()
    try:
        loaded = load_settings()
    except ConfigError as error:
        log_failure(log, "settings invalid", error)
        return EXIT_SETUP
    try:
        configure_logging(loaded.debug, loaded.log_path)
    except OSError as error:
        log_failure(log, "log folder not writable", error, path=loaded.log_path)
        return EXIT_SETUP
    if args.command == "serve":
        return _serve(loaded)
    return _command(_spec(args), loaded)


if __name__ == "__main__":
    sys.exit(main())
