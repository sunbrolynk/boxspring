"""library scan: index the cbz files already in the library, beside a running server."""

# Standard library
import argparse
import logging

# Internal
from app.cli.shared import EXIT_SETUP, SETUP_ERRORS, open_store
from app.core.config import Settings
from app.core.logging import log_failure, operation
from app.services.library.index import scan_library
from app.services.runs.execute import RunOutcome

log = logging.getLogger("app.cli")

COMMANDS = ("library",)


def add_parser(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    library = commands.add_parser("library", help="index the cbz files in the library")
    actions = library.add_subparsers(dest="action", required=True)
    actions.add_parser(
        "scan", help="add the cbz files found, refresh changed ones and forget missing ones"
    )


def library_command(args: argparse.Namespace, loaded: Settings) -> int:
    """The scan as one operation whose end line carries its counts; Ctrl+C exits 130."""
    try:
        with operation(f"library {args.action}", "cli", logger=log) as op:
            try:
                with open_store(loaded, lock=False) as (engine, service):
                    counts = scan_library(engine, service.current)
            except SETUP_ERRORS as error:
                op.set(error_type=type(error).__name__)
                op.failed(str(error))
                return EXIT_SETUP
            except Exception as error:
                log_failure(log, f"library {args.action} failed", error, exc_info=True)
                op.failed("unexpected error")
                return RunOutcome.CRASHED.exit_code
            op.set(**counts)
    except KeyboardInterrupt:
        return RunOutcome.CANCELLED.exit_code
    print(", ".join(f"{name.replace('_', ' ')} {count}" for name, count in counts.items()))
    return 0


def library_setup_failed(args: argparse.Namespace, error: BaseException) -> int:
    """A failure before the command could start: its start and end lines are logged here."""
    with operation(f"library {args.action}", "cli", logger=log) as op:
        op.set(error_type=type(error).__name__)
        op.failed(str(error))
    return EXIT_SETUP
