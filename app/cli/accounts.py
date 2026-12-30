"""user and token: the account and its API tokens, beside a running server."""

# Standard library
import argparse
import getpass
import logging
import sys

# Third party
from sqlalchemy import Engine

# Internal
from app.cli.shared import EXIT_SETUP, guarded, open_store
from app.core.config import ConfigError, Settings
from app.core.logging import elapsed_ms, fields_text, log_failure
from app.core.validation import MAX_SQLITE_INTEGER, is_row_id, parse_decimal
from app.services.auth import accounts, credentials
from app.services.auth.errors import (
    AccountExistsError,
    NoAccountError,
    RuleError,
    ScopeTooWideError,
)
from app.services.auth.scopes import SCOPE_WORDS, Scope
from app.services.runs.execute import RunOutcome

audit = logging.getLogger("app.auth")

EXIT_REFUSED = 1
COMMANDS = ("user", "token")


class RefusedError(Exception):
    """A user or token command the request itself rules out."""


# What a user or token command refuses with; each one exits EXIT_REFUSED.
REFUSALS = (RefusedError, RuleError, AccountExistsError, NoAccountError, ScopeTooWideError)


def _token_id(text: str) -> int:
    token_id = parse_decimal(text, max_digits=len(str(MAX_SQLITE_INTEGER)))
    if not is_row_id(token_id):
        raise argparse.ArgumentTypeError("a token id is a positive whole number")
    return token_id


def add_parsers(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    user = commands.add_parser("user", help="create the account or reset its password")
    user_actions = user.add_subparsers(dest="action", required=True)
    create = user_actions.add_parser("create", help="create the account")
    create.add_argument("username")
    reset = user_actions.add_parser(
        "reset-password", help="set a new password and sign out every session"
    )
    reset.add_argument("--revoke-tokens", action="store_true", help="revoke the API tokens too")
    reset.add_argument(
        "--disable-totp",
        action="store_true",
        help="turn two-factor sign-in off and delete the recovery codes",
    )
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
        engine,
        _read_password(args.password_stdin),
        revoke_tokens=args.revoke_tokens,
        disable_totp=args.disable_totp,
    )
    print(f"password reset; signed out {ended} sessions, revoked {revoked} tokens")
    if args.disable_totp:
        print("two-factor sign-in is off and the recovery codes are deleted")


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


def _audit(event: str, **fields: object) -> None:
    names, values = fields_text(fields)
    audit.info(event + names, *values)


def account_command(args: argparse.Namespace, loaded: Settings) -> int:
    """A user or token command; it writes beside a running server, so it takes the lock only
    to create or upgrade the database."""
    name = f"{args.command} {args.action}"
    _audit("cli command start", command=name)

    def body() -> int:
        with open_store(loaded, lock=False) as (engine, _service):
            try:
                (_user if args.command == "user" else _token)(args, engine)
            except REFUSALS as error:
                log_failure(
                    audit,
                    "cli command refused",
                    error,
                    level=logging.WARNING,
                    command=name,
                    duration_ms=elapsed_ms(),
                )
                return EXIT_REFUSED
        _audit("cli command done", command=name, duration_ms=elapsed_ms())
        return 0

    def failed(error: BaseException, outcome: RunOutcome) -> int:
        crashed = outcome is RunOutcome.CRASHED
        log_failure(
            audit,
            "cli command failed",
            error,
            exc_info=crashed,
            command=name,
            duration_ms=elapsed_ms(),
        )
        return outcome.exit_code

    return guarded(body, failed)


def account_setup_failed(args: argparse.Namespace, error: BaseException) -> int:
    """A failure before the command could log its start: both lines are logged here."""
    name = f"{args.command} {args.action}"
    _audit("cli command start", command=name)
    log_failure(audit, "cli command failed", error, command=name)
    return EXIT_SETUP
