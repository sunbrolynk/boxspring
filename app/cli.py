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
those already in the library). serve runs the web API on HOST:PORT, this computer only, until
stopped with Ctrl+C; while no account exists, each start writes a one-time setup code to
setup-code.txt beside the database. user and token manage the account and its API tokens and
work while the server runs; a password is asked twice on the terminal, or read as one line
from standard input with --password-stdin, never from the command line or the environment.
Exit codes:

    0  no gallery failed (a gallery nhentai does not have is not a failure),
       including a run with nothing to fetch
    1  any gallery failed, the run stopped early, or the search failed or was cut off;
       for user and token, the request was refused: a password that breaks a rule or
       two that differ, an account that already exists or does not exist yet, or no such
       token
    2  a settings or database error, an id file or log folder that cannot be used,
       a download while another download or the server uses the same database,
       for serve a HOST beyond this computer, a PORT already taken or something other
       than a regular file where the setup code goes, or for user no terminal to ask
       the password on without --password-stdin
    3  an unexpected error, including a server whose app failed to start
    130  stopped with Ctrl+C before it was done; queued page downloads are dropped

serve exits 0 when it is stopped, Ctrl+C included. user and token exit 0 when done.
"""

# Standard library
import argparse
import getpass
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
from app.db.session import MAX_SQLITE_INTEGER, is_row_id
from app.main import LOOPBACK_HOSTS, create_app
from app.services.auth import accounts, credentials
from app.services.auth.errors import (
    AccountExistsError,
    NoAccountError,
    RuleError,
    ScopeTooWideError,
)
from app.services.auth.scopes import SCOPE_WORDS, Scope
from app.services.auth.setup import write_setup_code
from app.services.library.archive import archive_gallery
from app.services.nhentai.client import ImageClient, NhentaiClient
from app.services.nhentai.gallery import fetch_gallery
from app.services.nhentai.validation import parse_decimal, parse_gallery_id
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
audit = logging.getLogger("app.auth")

EXIT_SETUP = RunOutcome.SETUP_FAILED.exit_code
# Everything opening the database and its settings can fail with; each one exits 2.
SETUP_ERRORS = (InstanceLockedError, DatabaseError, ConfigError, SQLAlchemyError, OSError)
EXIT_REFUSED = 1
ACCOUNT_COMMANDS = ("user", "token")


class RefusedError(Exception):
    """A user or token command the request itself rules out."""


# What a user or token command refuses with; each one exits EXIT_REFUSED.
REFUSALS = (RefusedError, RuleError, AccountExistsError, NoAccountError, ScopeTooWideError)


def _gallery_id(text: str) -> int:
    gallery_id = parse_gallery_id(text)
    if gallery_id is None:
        raise argparse.ArgumentTypeError("a gallery id is a positive whole number")
    return gallery_id


def _token_id(text: str) -> int:
    token_id = parse_decimal(text, max_digits=len(str(MAX_SQLITE_INTEGER)))
    if not is_row_id(token_id):
        raise argparse.ArgumentTypeError("a token id is a positive whole number")
    return token_id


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
                f"HOST={loaded.host} refused: this version only listens on this computer; "
                "use 127.0.0.1, ::1 or localhost"
            )
        with _open_store(loaded, lock=True) as (engine, service), _bind(loaded) as listener:
            digest = write_setup_code(engine, loaded.database_path)
            app = create_app(engine=engine, settings=service, setup_digest=digest)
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


def _read_password(from_stdin: bool) -> str:
    """One line from standard input, or the password typed twice on the terminal."""
    if from_stdin:
        return sys.stdin.readline().removesuffix("\n").removesuffix("\r")
    if not sys.stdin.isatty():
        raise ConfigError("no terminal to ask the password on; pipe it in with --password-stdin")
    password = getpass.getpass("New password: ")
    if getpass.getpass("The same password again: ") != password:
        raise RefusedError("the two passwords differ")
    return password


def _user(args: argparse.Namespace, engine: Engine) -> None:
    if args.action == "create":
        username, password_hash = accounts.new_account(
            args.username, _read_password(args.password_stdin)
        )
        accounts.insert_first_account(engine, username, password_hash, via="cli")
        print("account created; sign in with it")
        return
    ended, revoked = accounts.reset_password(
        engine, _read_password(args.password_stdin), revoke_tokens=args.revoke_tokens
    )
    print(f"password reset; signed out {ended} sessions, revoked {revoked} tokens")


def _token(args: argparse.Namespace, engine: Engine) -> None:
    if args.action == "create":
        user_id, _username = accounts.the_account(engine)
        request = credentials.TokenRequest(
            args.name, Scope.from_word(args.scope), args.expires_days
        )
        secret, row = credentials.create_token(engine, user_id, request, via="cli")
        print(secret)
        print(
            f"token {row['id']} created, expires {row['expires_at']}; it is not shown again",
            file=sys.stderr,
        )
    elif args.action == "list":
        print("id\tname\tscope\tprefix\tcreated\tlast used\texpires\trevoked")
        for row in credentials.list_tokens(engine):
            fields = ("id", "name", "scope", "display_prefix", "created_at", "last_used_at")
            values = [*(row[key] for key in fields), row["expires_at"], row["revoked_at"]]
            print("\t".join("-" if value is None else str(value) for value in values))
    elif not credentials.revoke_token(engine, args.id, via="cli"):
        raise RefusedError(f"no live token {args.id}")


def _account_command(args: argparse.Namespace, loaded: Settings) -> int:
    """A user or token command; it writes beside a running server, so it takes no lock."""
    name = f"{args.command} {args.action}"
    audit.info("cli command start command=%s", name)

    def body() -> int:
        with _open_store(loaded, lock=False) as (engine, _service):
            try:
                (_user if args.command == "user" else _token)(args, engine)
            except REFUSALS as error:
                log_failure(
                    audit, "cli command refused", error, level=logging.WARNING, command=name
                )
                return EXIT_REFUSED
        audit.info("cli command done command=%s", name)
        return 0

    def failed(error: BaseException, outcome: RunOutcome) -> int:
        crashed = outcome is RunOutcome.CRASHED
        log_failure(audit, "cli command failed", error, exc_info=crashed, command=name)
        return outcome.exit_code

    return _guarded(body, failed)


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
    user = commands.add_parser("user", help="create the account or reset its password")
    user_actions = user.add_subparsers(dest="action", required=True)
    create = user_actions.add_parser("create", help="create the account")
    create.add_argument("username")
    reset = user_actions.add_parser(
        "reset-password", help="set a new password and sign out every session"
    )
    reset.add_argument("--revoke-tokens", action="store_true", help="revoke the API tokens too")
    for action in (create, reset):
        action.add_argument(
            "--password-stdin", action="store_true", help="read the password from standard input"
        )
    token = commands.add_parser("token", help="manage API tokens for scripts")
    token_actions = token.add_subparsers(dest="action", required=True)
    token_create = token_actions.add_parser("create", help="create a token, shown once")
    token_create.add_argument("--name", required=True)
    token_create.add_argument("--scope", required=True, choices=SCOPE_WORDS)
    token_create.add_argument(
        "--expires-days", type=int, default=credentials.TOKEN_DAYS_DEFAULT, metavar="DAYS"
    )
    token_actions.add_parser("list", help="list every token, revoked ones too")
    token_actions.add_parser("revoke", help="revoke a token").add_argument(
        "id", type=_token_id, metavar="ID"
    )
    return parser


def _early_failure(
    args: argparse.Namespace, spec: RunSpec | None, event: str, error: BaseException
) -> int:
    """A failure before the command could log its start: both lines are logged here."""
    if args.command in ACCOUNT_COMMANDS:
        name = f"{args.command} {args.action}"
        audit.info("cli command start command=%s", name)
        log_failure(audit, "cli command failed", error, command=name)
        return EXIT_SETUP
    if spec is None:
        return _server_failed(error, RunOutcome.SETUP_FAILED, announced=False)
    return _run_failed(spec, event, error, RunOutcome.SETUP_FAILED)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command line and return its exit code."""
    parser = _parser()
    args = parser.parse_args(argv)
    spec = None
    if args.command in ("metadata", "download"):
        try:
            spec = _spec(args)
        except ValueError as error:
            # The message names the rule, never the value given.
            parser.error(f"argument {'--tags' if args.tags else '--ids'}: {error}")
    configure_logging()
    try:
        loaded = load_settings()
    except ConfigError as error:
        return _early_failure(args, spec, "settings invalid", error)
    try:
        configure_logging(loaded.debug, loaded.log_path)
    except OSError as error:
        return _early_failure(args, spec, "log folder not writable", error)
    if args.command in ACCOUNT_COMMANDS:
        return _account_command(args, loaded)
    if spec is None:
        return _serve(loaded)
    return _command(spec, loaded)


if __name__ == "__main__":
    sys.exit(main())
