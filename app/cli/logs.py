"""logs: list, show, follow and bundle the log files, read straight from the log folder.

No server is needed; the names and checks are the ones the web API uses.
"""

# Standard library
import argparse
import logging
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from time import sleep
from typing import Any

# Internal
from app.cli.shared import EXIT_SETUP, SETUP_ERRORS, open_store
from app.core.config import Settings
from app.core.logging import LEVELS, SERVER_LOG, Op, log_failure, operation
from app.core.validation import parse_decimal
from app.services.logs import bundle, reader
from app.services.logs.bundle import BundleRefusedError
from app.services.logs.names import LogNotFoundError
from app.services.logs.reader import NoSuchLineError
from app.services.runs.execute import RunOutcome

log = logging.getLogger("app.cli")

COMMANDS = ("logs",)
EXIT_REFUSED = 1
DEFAULT_CONTEXT = 5
MAX_LINE = sys.maxsize
FOLLOW_TAIL_BYTES = 4096
POLL_SECONDS = 1.0
REFUSALS = (LogNotFoundError, NoSuchLineError, BundleRefusedError)
# Lines the app writes are escaped already; this keeps a file it did not write from sending
# terminal control sequences.
_UNSAFE = {code: f"\\x{code:02x}" for code in (*range(0x20), *range(0x7F, 0xA0)) if code != 0x09}


def _whole(low: int, high: int, what: str) -> Callable[[str], int]:
    def parsed(text: str) -> int:
        value = parse_decimal(text, max_digits=19)
        if value is None or not low <= value <= high:
            raise argparse.ArgumentTypeError(f"{what} is a whole number from {low} to {high}")
        return value

    return parsed


_line = _whole(1, MAX_LINE, "a line")


def add_parser(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    logs = commands.add_parser("logs", help="list, read, follow or bundle the log files")
    actions = logs.add_subparsers(dest="action", required=True)
    actions.add_parser("list", help="list the log files")
    show = actions.add_parser(
        "show", help="print a log file's lines, numbered as the web app numbers them"
    )
    show.add_argument("path", help="server.log, runs/12.log, or runs/12.log:340 for --line 340")
    show.add_argument("--no-numbers", action="store_true", help="print the lines as they are")
    show.add_argument("--line", type=_line, metavar="N")
    show.add_argument(
        "--context",
        type=_whole(0, 100_000, "a context"),
        metavar="K",
        help=f"lines before and after --line, {DEFAULT_CONTEXT} unless given",
    )
    show.add_argument("--level", choices=LEVELS, help="this level and worse only")
    show.add_argument("--grep", metavar="TEXT", help="lines holding TEXT, ignoring case")
    show.add_argument(
        "--tail",
        type=_whole(1, reader.MAX_READ_BYTES, "a tail"),
        metavar="BYTES",
        help=f"how much of the end to read, {reader.DEFAULT_TAIL_BYTES} unless given",
    )
    follow = actions.add_parser("follow", help="print new lines as they are written")
    follow.add_argument("path", nargs="?", default=SERVER_LOG)
    pack = actions.add_parser(
        "bundle", help="zip server.log and chosen logs, redacted, for a bug report"
    )
    pack.add_argument("--out", type=Path, metavar="FILE")
    pack.add_argument("--include", nargs="+", default=[], metavar="PATH")
    pack.add_argument("--include-security", action="store_true", help="add security.log")


def usage_error(args: argparse.Namespace) -> str | None:
    """What is wrong with how logs show was asked for, None when nothing; a `path:N` path
    becomes path and --line N."""
    if args.action != "show":
        return None
    path, line = reader.split_pointer(args.path)
    if line is not None:
        if args.line is not None:
            return "give the line once, as path:N or as --line N"
        try:
            args.path, args.line = path, _line(str(line))
        except argparse.ArgumentTypeError as error:
            return str(error)
    if args.context is not None and args.line is None:
        return "--context needs --line N or path:N"
    if args.tail is not None and args.line is not None:
        return "--tail reads the end of the file and cannot go with a line"
    return None


def _print(lines: list[dict[str, Any]], numbers: bool, marked: int | None = None) -> None:
    for line in lines:
        text = line["raw"].decode("utf-8", "replace").removesuffix("\r").translate(_UNSAFE)
        if numbers:
            mark = "" if marked is None else ">" if line["n"] == marked else " "
            text = f"{mark}{line['n']:>6} | {text}"
        print(text, flush=True)


def _list(args: argparse.Namespace, settings: Settings, op: Op) -> None:
    files = reader.list_logs(settings.log_path, ())["files"]
    op.set(files=len(files))
    if not files:
        print(f"no log files in {settings.log_path}", file=sys.stderr)
        return
    print(f"{'path':<28} {'kind':<8} {'bytes':>12} modified")
    for file in files:
        print(f"{file['path']:<28} {file['kind']:<8} {file['bytes']:>12} {file['modified']}")


def _show(args: argparse.Namespace, settings: Settings, op: Op) -> None:
    filters = {"level": args.level, "q": args.grep}
    if args.line is None:
        tail = args.tail or reader.DEFAULT_TAIL_BYTES
        found = reader.read_lines(
            settings.log_path, args.path, tail_bytes=tail, keep_raw=True, **filters
        )
        lines = found["lines"]
        if found["truncated"]:
            print("earlier lines left out; use --tail BYTES or --line N", file=sys.stderr)
    else:
        context = DEFAULT_CONTEXT if args.context is None else args.context
        lines = reader.read_around(settings.log_path, args.path, args.line, context, **filters)
    op.set(lines=len(lines))
    if not lines:
        print("no lines to show", file=sys.stderr)
    _print(lines, not args.no_numbers, args.line)


def _follow(args: argparse.Namespace, settings: Settings, op: Op) -> None:
    found = reader.read_lines(
        settings.log_path, args.path, tail_bytes=FOLLOW_TAIL_BYTES, keep_raw=True
    )
    while True:
        if found["reset"]:
            print(f"--- {args.path} was rotated; following the new file ---", file=sys.stderr)
        _print(found["lines"], True)
        cursor = found["cursor"]
        sleep(POLL_SECONDS)
        try:
            found = reader.read_lines(
                settings.log_path,
                args.path,
                tail_bytes=reader.MAX_READ_BYTES,
                after=cursor,
                keep_raw=True,
            )
        except LogNotFoundError:
            # A rotated file is recreated only when the next line is written.
            found = {"reset": False, "lines": [], "cursor": cursor}


class Stored:
    """The settings to read the logs with, and the facts the bundle summary needs.

    read is False when the database could not be read; the settings are then the
    environment's and config file's only, and accounts is None.
    """

    def __init__(self, loaded: Settings) -> None:
        self.settings = loaded
        self.read = False
        self.zone = {"name": loaded.timezone or "system", "source": "unknown, database not read"}
        self.accounts: tuple[int, int] | None = None
        try:
            with open_store(loaded, lock=False) as (engine, service):
                found = service.current, service.timezone(), bundle.account_counts(engine)
            self.settings, self.zone, self.accounts = found
            self.read = True
        except SETUP_ERRORS as error:
            # The logs are most wanted when the database is the trouble, so they stay readable.
            log_failure(
                log,
                "stored settings not read; using the environment and config file",
                error,
                level=logging.WARNING,
            )


def _bundle(args: argparse.Namespace, stored: Stored, op: Op) -> None:
    out = args.out or Path(f"boxspring-logs-{datetime.now(UTC):%Y%m%dT%H%M%SZ}.zip")
    names = bundle.chosen(args.include, args.include_security)
    text = bundle.summary(stored.settings, stored.zone, stored.accounts)
    total = bundle.write_bundle(stored.settings.log_path, out, names, text)
    op.set(out=out, files=len(names), bytes_read=total)
    print(f"wrote {out}: {len(names)} log files and summary.txt, redacted")
    if not stored.read:
        print(
            "the database could not be read, so an API key stored there was not hidden; "
            "check the zip before sharing it"
        )


def logs_command(args: argparse.Namespace, loaded: Settings) -> int:
    """One logs action as an operation; Ctrl+C ends it stopped and exits 130."""
    fields = {"path": args.path} if args.action in ("show", "follow") else {}
    try:
        with operation(f"logs {args.action}", "cli", logger=log, **fields) as op:
            try:
                stored = Stored(loaded)
                if args.action == "bundle":
                    _bundle(args, stored, op)
                else:
                    {"list": _list, "show": _show, "follow": _follow}[args.action](
                        args, stored.settings, op
                    )
            except REFUSALS as error:
                op.refused(str(error))
                return EXIT_REFUSED
            except SETUP_ERRORS as error:
                op.set(error_type=type(error).__name__)
                op.failed(str(error))
                return EXIT_SETUP
            except Exception as error:
                log_failure(log, f"logs {args.action} failed", error, exc_info=True)
                op.failed("unexpected error")
                return RunOutcome.CRASHED.exit_code
    except KeyboardInterrupt:
        return RunOutcome.CANCELLED.exit_code
    return 0


def logs_setup_failed(args: argparse.Namespace, error: BaseException) -> int:
    """A failure before the command could start: its start and end lines are logged here."""
    with operation(f"logs {args.action}", "cli", logger=log) as op:
        op.set(error_type=type(error).__name__)
        op.failed(str(error))
    return EXIT_SETUP
