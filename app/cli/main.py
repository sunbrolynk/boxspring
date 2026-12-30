"""Command line entry point.

    python -m app.cli metadata (--ids ID ... | --downloadme FILE | --tags TERM ...)
    python -m app.cli download (--ids ID ... | --downloadme FILE | --tags TERM ...)
    python -m app.cli serve
    python -m app.cli user create USERNAME [--password-stdin]
    python -m app.cli user reset-password [--revoke-tokens] [--password-stdin]
    python -m app.cli token create --name NAME --scope read|run|admin [--expires-days DAYS]
    python -m app.cli token list
    python -m app.cli token revoke ID
    python -m app.cli logs list
    python -m app.cli logs show PATH[:LINE] [--line N [--context K]] [--level LEVEL]
                                [--grep TEXT] [--tail BYTES] [--no-numbers]
    python -m app.cli logs follow [PATH]
    python -m app.cli logs bundle [--out FILE] [--include PATH ...] [--include-security]
    python -m app.cli openapi [--out FILE]
    python -m app.cli library scan

metadata fills the database with gallery metadata; download also builds each gallery's
cbz in the library, fetching metadata first when it is not in the database. Both print
how many galleries were saved, not found and failed (download also counts skipped,
those already in the library). serve runs the web API on HOST:PORT until stopped with
Ctrl+C. It answers to the loopback names plus ALLOWED_HOSTS, or to any Host name when both
that and TRUSTED_PROXIES are unset and HOST is beyond this computer. While no account exists,
each start writes a one-time setup code to setup-code.txt beside the database. user and
token manage the account and its API tokens and work while the server runs; a password is
asked twice on the terminal, or read as one line from standard input with --password-stdin,
never from the command line or the environment. logs reads the log folder directly, with
no server needed: show numbers lines as the API does, follow prints new lines until
Ctrl+C, and bundle writes a redacted zip for a bug report, owner-only and never over an
existing file. A download that logged a warning or error ends with where the last one is,
for example `see runs/12.log:340`. openapi prints the web API's OpenAPI document, or writes
it to FILE, built from the code alone without settings, a database or the network.
library scan indexes the cbz files already in the library: it adds the ones found, refreshes
changed ones and forgets ones gone, never touching a file, works while the server runs, and
forgets nothing when it finds no cbz at all. A download indexes what it saves on its own.
Exit codes:

    0  no gallery failed (a gallery nhentai does not have is not a failure),
       including a run with nothing to fetch
    1  any gallery failed, the run stopped early, or the search failed or was cut off;
       for user and token, the request was refused: a password that breaks a rule or
       two that differ, an account that already exists or does not exist yet, or no such
       token; for logs, no such log file or line, or a bundle that is refused
    2  a settings or database error, an id file or log folder that cannot be used,
       a download while another download or the server uses the same database,
       for serve a HOST or PORT it cannot listen on or something other than a regular
       file where the setup code goes, or for user no terminal to ask
       the password on without --password-stdin, for openapi a FILE it cannot write,
       or for library scan a library or split folder that cannot be read, or a library with
       no cbz while galleries are indexed
    3  an unexpected error, including a server whose app failed to start
    130  stopped with Ctrl+C before it was done; queued page downloads are dropped;
       also how logs follow is stopped

serve exits 0 when it is stopped, Ctrl+C included. user, token, logs, openapi and library
exit 0 when done.
"""

# Standard library
import argparse
from collections.abc import Sequence

# Internal
from app.cli import accounts, library, logs, openapi, runs, serve
from app.cli.shared import setup_failed
from app.core.config import ConfigError, load_settings
from app.core.logging import Op, bound, configure_logging
from app.services.runs.execute import RunOutcome
from app.services.runs.spec import RunSpec
from app.services.settings import apply_logging


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    commands = parser.add_subparsers(dest="command", required=True)
    runs.add_parsers(commands)
    serve.add_parser(commands)
    accounts.add_parsers(commands)
    logs.add_parser(commands)
    openapi.add_parser(commands)
    library.add_parser(commands)
    return parser


def _early_failure(
    args: argparse.Namespace, spec: RunSpec | None, event: str, error: BaseException
) -> int:
    """A failure before the command could log its start: both lines are logged here."""
    if args.command in accounts.COMMANDS:
        return accounts.account_setup_failed(args, error)
    if args.command in (*logs.COMMANDS, *library.COMMANDS):
        return setup_failed(args, error)
    if spec is None:
        return serve.server_failed(error, RunOutcome.SETUP_FAILED, announced=False)
    return runs.run_failed(spec, event, error, RunOutcome.SETUP_FAILED)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command line and return its exit code."""
    parser = _parser()
    args = parser.parse_args(argv)
    spec = None
    if args.command in runs.COMMANDS:
        try:
            spec = runs.spec_of(args)
        except ValueError as error:
            # The message names the rule, never the value given.
            parser.error(f"argument {'--tags' if args.tags else '--ids'}: {error}")
    if args.command in logs.COMMANDS and (problem := logs.usage_error(args)):
        parser.error(problem)
    if args.command in openapi.COMMANDS:
        # Nothing to log or load: the document comes from the code alone.
        return openapi.openapi_command(args)
    # The command's own start and end lines are this op's pair. Not for serve: every request
    # would inherit the actor and op.
    if args.command == "serve":
        return _command(args, spec)
    name = " ".join(filter(None, (args.command, getattr(args, "action", None))))
    with bound(Op(name), "cli"):
        return _command(args, spec)


def _command(args: argparse.Namespace, spec: RunSpec | None) -> int:
    configure_logging()
    try:
        loaded = load_settings()
    except ConfigError as error:
        return _early_failure(args, spec, "settings invalid", error)
    apply_logging(loaded)
    try:
        configure_logging(loaded.debug, loaded.log_path)
    except OSError as error:
        return _early_failure(args, spec, "log folder not writable", error)
    if args.command in accounts.COMMANDS:
        return accounts.account_command(args, loaded)
    if args.command in logs.COMMANDS:
        return logs.logs_command(args, loaded)
    if args.command in library.COMMANDS:
        return library.library_command(args, loaded)
    if spec is None:
        return serve.serve(loaded)
    return runs.run_command(spec, loaded)
