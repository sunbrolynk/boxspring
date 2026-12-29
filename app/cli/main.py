"""Command line entry point.

    python -m app.cli metadata (--ids ID ... | --downloadme FILE | --tags TERM ...)
    python -m app.cli download (--ids ID ... | --downloadme FILE | --tags TERM ...)
    python -m app.cli serve
    python -m app.cli user create USERNAME [--password-stdin]
    python -m app.cli user reset-password [--revoke-tokens] [--password-stdin]
    python -m app.cli token create --name NAME --scope read|run|admin [--expires-days DAYS]
    python -m app.cli token list
    python -m app.cli token revoke ID

metadata fills the database with gallery metadata; download also builds each gallery's
cbz in the library, fetching metadata first when it is not in the database. Both print
how many galleries were saved, not found and failed (download also counts skipped,
those already in the library). serve runs the web API on HOST:PORT until stopped with
Ctrl+C. It answers to the loopback names plus ALLOWED_HOSTS, or to any Host name when both
that and TRUSTED_PROXIES are unset and HOST is beyond this computer. While no account exists,
each start writes a one-time setup code to setup-code.txt beside the database. user and
token manage the account and its API tokens and work while the server runs; a password is
asked twice on the terminal, or read as one line from standard input with --password-stdin,
never from the command line or the environment.
Exit codes:

    0  no gallery failed (a gallery nhentai does not have is not a failure),
       including a run with nothing to fetch
    1  any gallery failed, the run stopped early, or the search failed or was cut off;
       for user and token, the request was refused: a password that breaks a rule or
       two that differ, an account that already exists or does not exist yet, or no such
       token
    2  a settings or database error, an id file or log folder that cannot be used,
       a download while another download or the server uses the same database,
       for serve a HOST or PORT it cannot listen on or something other than a regular
       file where the setup code goes, or for user no terminal to ask
       the password on without --password-stdin
    3  an unexpected error, including a server whose app failed to start
    130  stopped with Ctrl+C before it was done; queued page downloads are dropped

serve exits 0 when it is stopped, Ctrl+C included. user and token exit 0 when done.
"""

# Standard library
import argparse
from collections.abc import Sequence

# Internal
from app.cli import accounts, runs, serve
from app.core.config import ConfigError, load_settings
from app.core.logging import Op, configure_logging, current_actor, current_op
from app.services.runs.execute import RunOutcome
from app.services.runs.spec import RunSpec


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    commands = parser.add_subparsers(dest="command", required=True)
    runs.add_parsers(commands)
    serve.add_parser(commands)
    accounts.add_parsers(commands)
    return parser


def _early_failure(
    args: argparse.Namespace, spec: RunSpec | None, event: str, error: BaseException
) -> int:
    """A failure before the command could log its start: both lines are logged here."""
    if args.command in accounts.COMMANDS:
        return accounts.account_setup_failed(args, error)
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
    # Every line of the command carries actor=cli and one op id; the command's own start and
    # end lines (run or account command) are the operation's pair. Not serve: every request
    # would inherit them, and requests carry their own.
    if args.command == "serve":
        return _command(args, spec)
    name = " ".join(filter(None, (args.command, getattr(args, "action", None))))
    actor, op = current_actor.set("cli"), current_op.set(Op(name))
    try:
        return _command(args, spec)
    finally:
        current_op.reset(op)
        current_actor.reset(actor)


def _command(args: argparse.Namespace, spec: RunSpec | None) -> int:
    configure_logging()
    try:
        loaded = load_settings()
    except ConfigError as error:
        return _early_failure(args, spec, "settings invalid", error)
    try:
        configure_logging(loaded.debug, loaded.log_path)
    except OSError as error:
        return _early_failure(args, spec, "log folder not writable", error)
    if args.command in accounts.COMMANDS:
        return accounts.account_command(args, loaded)
    if spec is None:
        return serve.serve(loaded)
    return runs.run_command(spec, loaded)
