# Standard library
import argparse
import io
import re
import sqlite3
import sys
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

# Third party
import pytest

# Internal
from app.cli import main as cli
from app.core.config import IGNORED_KEYS, SETTING_KEYS
from app.core.validation import MAX_SQLITE_INTEGER
from app.db.adopt import prepare_database
from app.services.auth.passwords import Check, check_password
from app.services.auth.scopes import SCOPE_WORDS
from tests.conftest import BEHIND_KINDS, SENTINEL_SEED, FakeClock, build_db_behind, rows
from tests.core.test_instance import held_elsewhere
from tests.services.auth.conftest import turn_on
from tests.support import cheap_owner_hash, cookie, log_in, restored_logging, serve, session_of

PASSWORD = "the command line passphrase 2f8"
OTHER = "a different passphrase entirely 6"
SECRET_ENV = ("PASSWORD", "NHA_PASSWORD", "ADMIN_PASSWORD", "USER_PASSWORD")


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cheap_scrypt: None) -> Iterator[None]:
    monkeypatch.chdir(tmp_path)
    for key in (*SETTING_KEYS, *IGNORED_KEYS):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "db" / "db.sqlite"))
    monkeypatch.setenv("LIBRARY_PATH", str(tmp_path / "library"))
    monkeypatch.setenv("LOG_PATH", str(tmp_path / "log"))
    with restored_logging():
        yield


class Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


def typed(monkeypatch: pytest.MonkeyPatch, *answers: str) -> list[str]:
    """Answer getpass prompts in order on a terminal; returns the prompts asked."""
    prompts: list[str] = []
    queue = list(answers)

    def getpass(prompt: str = "") -> str:
        prompts.append(prompt)
        return queue.pop(0)

    monkeypatch.setattr(sys, "stdin", Terminal())
    monkeypatch.setattr("app.cli.accounts.getpass.getpass", getpass)
    return prompts


def piped(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(text))


def server_log(root: Path) -> str:
    return (root / "log" / "server.log").read_text(encoding="utf-8")


def users(root: Path) -> list[tuple[object, ...]]:
    return rows(root / "db" / "db.sqlite", "SELECT username FROM app_user")


def create(monkeypatch: pytest.MonkeyPatch, name: str = "owner") -> int:
    piped(monkeypatch, PASSWORD + "\n")
    return cli.main(["user", "create", name, "--password-stdin"])


def test_user_create_asks_the_password_twice_on_a_terminal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    prompts = typed(monkeypatch, PASSWORD, PASSWORD)
    assert cli.main(["user", "create", "owner"]) == 0
    assert len(prompts) == 2
    assert users(tmp_path) == [("owner",)]


def test_two_different_passwords_exit_1_and_create_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    typed(monkeypatch, PASSWORD, OTHER)
    assert cli.main(["user", "create", "owner"]) == 1
    assert users(tmp_path) == []
    text = server_log(tmp_path)
    assert 'cli command refused command="user create"' in text and "differ" in text
    assert PASSWORD not in text and OTHER not in text


def test_without_a_terminal_or_password_stdin_user_create_exits_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    piped(monkeypatch, PASSWORD + "\n")
    for key in SECRET_ENV:
        monkeypatch.setenv(key, PASSWORD)
    assert cli.main(["user", "create", "owner"]) == 2
    assert users(tmp_path) == []
    assert "--password-stdin" in server_log(tmp_path)


def test_password_stdin_reads_one_line_without_its_line_ending(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    piped(monkeypatch, PASSWORD + "\r\nignored second line\n")
    assert cli.main(["user", "create", "owner", "--password-stdin"]) == 0
    [(stored,)] = rows(tmp_path / "db" / "db.sqlite", "SELECT password_hash FROM app_user")
    assert check_password(PASSWORD, stored) is Check.MATCH


@pytest.mark.parametrize(
    "argv",
    [
        ["user", "create", "owner", "--password", PASSWORD],
        ["user", "create", "owner", PASSWORD],
        ["user", "reset-password", PASSWORD],
        ["user", "reset-password", "--password=" + PASSWORD],
    ],
)
def test_a_password_on_the_command_line_is_refused(
    argv: list[str], capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    with pytest.raises(SystemExit) as stopped:
        cli.main(argv)
    assert stopped.value.code == 2
    assert not (tmp_path / "db").exists()


def test_a_rule_breaking_password_exits_1_without_repeating_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    piped(monkeypatch, "owner owner owner owner\n")
    assert cli.main(["user", "create", "owner", "--password-stdin"]) == 1
    captured = capsys.readouterr()
    assert "contains the username" in server_log(tmp_path)
    for text in (captured.out, captured.err, server_log(tmp_path)):
        assert "owner owner owner owner" not in text
    assert users(tmp_path) == []


def test_each_command_logs_start_and_done_or_refused_in_the_audit_log(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert create(monkeypatch) == 0
    assert create(monkeypatch, "second") == 1
    assert cli.main(["token", "revoke", "7"]) == 1
    text = server_log(tmp_path)
    lines = [line for line in text.splitlines() if "app.auth" in line and "cli command" in line]
    events = [
        line.split("cli command ", 1)[1].split(" error_type")[0].split(" duration_ms")[0]
        for line in lines
    ]
    assert events == [
        'start command="user create"',
        'done command="user create"',
        'start command="user create"',
        'refused command="user create"',
        'start command="token revoke"',
        'refused command="token revoke"',
    ]
    assert PASSWORD not in text and PASSWORD not in capsys.readouterr().err


def test_a_database_failure_logs_failed_and_exits_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "db").mkdir()
    (tmp_path / "db" / "db.sqlite").write_bytes(b"not a database " * 100)
    assert cli.main(["token", "list"]) == 2
    text = server_log(tmp_path)
    assert 'cli command start command="token list"' in text
    assert re.search(
        r'cli command failed command="token list" duration_ms=\d+ error_type=DatabaseError', text
    )


@pytest.mark.parametrize("argv", [["user", "create", "x"], ["token", "list"]])
def test_an_early_settings_failure_is_logged_as_the_command_not_a_server_start(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    monkeypatch.setenv("DOWNLOAD_WORKERS", "0")
    assert cli.main(argv) == 2
    err = capsys.readouterr().err
    name = " ".join(argv[:2])
    assert f'cli command start command="{name}"' in err
    assert f'cli command failed command="{name}" error_type=ConfigError' in err
    assert "server start" not in err


def test_tokens_are_created_shown_once_listed_without_secret_and_revoked_once(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    assert cli.main(["token", "list"]) == 0  # works without an account too
    assert create(monkeypatch) == 0
    capsys.readouterr()
    assert cli.main(["token", "create", "--name", "backup", "--scope", "run"]) == 0
    made = capsys.readouterr()
    secret = made.out.strip()
    assert secret.startswith("bxs_") and len(secret) == 47
    assert "token 1 created" in made.err and secret not in made.err
    assert cli.main(["token", "list"]) == 0
    listed = capsys.readouterr().out
    assert "backup\trun\t" + secret[:12] in listed and secret not in listed
    assert cli.main(["token", "revoke", "1"]) == 0
    assert cli.main(["token", "revoke", "1"]) == 1
    assert secret not in server_log(tmp_path)


@pytest.mark.parametrize(
    "argv",
    [
        ["token", "create", "--name", "x", "--scope", "owner"],
        ["token", "revoke", "0"],
        ["token", "revoke", "-1"],
        ["token", "revoke", "abc"],
        ["token", "revoke", str(2**63)],
    ],
)
def test_a_bad_scope_or_token_id_is_a_usage_error(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        cli.main(argv)
    assert stopped.value.code == 2


@pytest.mark.parametrize("days", ["0", "3651"])
def test_a_token_expiry_out_of_range_exits_1(monkeypatch: pytest.MonkeyPatch, days: str) -> None:
    assert create(monkeypatch) == 0
    argv = ["token", "create", "--name", "x", "--scope", "read", "--expires-days", days]
    assert cli.main(argv) == 1


def test_a_token_without_an_account_exits_1(monkeypatch: pytest.MonkeyPatch) -> None:
    assert cli.main(["token", "create", "--name", "x", "--scope", "read"]) == 1


@pytest.mark.parametrize("revoke", [False, True])
def test_a_reset_while_serving_signs_out_on_the_very_next_request(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: FakeClock, revoke: bool
) -> None:
    with serve(tmp_path, clock) as server:
        server.sql("UPDATE app_user SET password_hash = ?", cheap_owner_hash())
        token = {"Authorization": server.http.headers.pop("Authorization")}
        secret = session_of(log_in(server.http))
        assert server.http.get("/api/session", headers=cookie(secret)).status_code == 200
        piped(monkeypatch, PASSWORD + "\n")
        argv = ["user", "reset-password", "--password-stdin"]
        assert cli.main(argv + (["--revoke-tokens"] if revoke else [])) == 0
        assert server.http.get("/api/session", headers=cookie(secret)).status_code == 401
        token_status = server.http.get("/api/session", headers=token).status_code
        assert token_status == (401 if revoke else 200)
        assert log_in(server.http).status_code == 401
        assert log_in(server.http, PASSWORD).status_code == 204


def token_create_choices() -> tuple[str, ...]:
    """The --scope choices `token create` offers."""
    parser = cli._parser()
    [commands] = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    [actions] = [
        a for a in commands.choices["token"]._actions if isinstance(a, argparse._SubParsersAction)
    ]
    [scope] = [a for a in actions.choices["create"]._actions if a.dest == "scope"]
    assert scope.choices is not None
    return tuple(scope.choices)


def test_the_cli_offers_exactly_the_scope_words_in_their_order() -> None:
    assert token_create_choices() == SCOPE_WORDS


def test_a_token_id_past_sqlites_largest_integer_exits_2_before_the_database_opens(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def never(_path: Path, **_options: object) -> None:
        raise AssertionError("the database was opened")

    monkeypatch.setattr("app.cli.shared.prepare_database", never)
    monkeypatch.setattr("app.cli.shared.prepare_unlocked", never)
    with pytest.raises(SystemExit) as stopped:
        cli.main(["token", "revoke", str(MAX_SQLITE_INTEGER + 1)])
    assert stopped.value.code == 2
    assert not (tmp_path / "db").exists()


def test_the_largest_token_id_is_accepted_and_refused_only_as_no_live_token(
    tmp_path: Path,
) -> None:
    assert cli.main(["token", "revoke", str(MAX_SQLITE_INTEGER)]) == 1
    text = server_log(tmp_path)
    assert re.search(
        r'cli command refused command="token revoke" duration_ms=\d+ error_type=RefusedError '
        rf"error=no live token {MAX_SQLITE_INTEGER}",
        text,
    )


@pytest.mark.parametrize("disable", [False, True])
def test_reset_password_turns_two_factor_off_only_with_disable_totp(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    disable: bool,
) -> None:
    assert create(monkeypatch) == 0
    database = tmp_path / "db" / "db.sqlite"
    engine = prepare_database(database)
    try:
        codes = turn_on(engine)
    finally:
        engine.dispose()
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute(
            "UPDATE app_user SET totp_pending_secret = 'P', totp_last_step = 5, totp_failures = 7"
        )
    capsys.readouterr()
    piped(monkeypatch, OTHER + "\n")
    argv = ["user", "reset-password", "--password-stdin"]
    assert cli.main(argv + (["--disable-totp"] if disable else [])) == 0
    out = capsys.readouterr().out
    state = rows(
        database,
        "SELECT totp_secret, totp_pending_secret, totp_last_step, totp_failures FROM app_user",
    )
    left = rows(database, "SELECT count(*) FROM app_recovery_code")
    text = server_log(tmp_path)
    if disable:
        assert (state, left) == ([(None, None, None, 0)], [(0,)])
        assert "WARNING" in next(
            line for line in text.splitlines() if "two-factor turned off user_id=1 via=cli" in line
        )
        assert "two-factor sign-in is off" in out
    else:
        assert (state, left) == ([(SENTINEL_SEED, "P", 5, 7)], [(10,)])
        assert "two-factor turned off" not in text and "two-factor" not in out
    assert SENTINEL_SEED not in text and not any(c in text for c in codes)


def test_a_command_writes_its_very_first_line_in_the_configured_zone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("TIMEZONE", "Asia/Tokyo")
    monkeypatch.setenv("TZ", "UTC")
    assert create(monkeypatch) == 0
    security = (tmp_path / "log" / "security.log").read_text(encoding="utf-8").splitlines()
    assert security and all(re.match(r"^\[[^\]]+\+09:00\] ", line) for line in security)
    assert "cli command start" in security[0]


def database(root: Path) -> Path:
    return root / "db" / "db.sqlite"


def test_user_and_token_work_beside_a_lock_holder_on_a_current_database(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    prepare_database(database(tmp_path)).dispose()
    with held_elsewhere(database(tmp_path)):
        assert create(monkeypatch) == 0
        assert cli.main(["token", "list"]) == 0
    assert users(tmp_path) == [("owner",)]


@pytest.mark.parametrize("kind", [*BEHIND_KINDS, "fresh"])
@pytest.mark.parametrize("argv", [["user", "create", "owner"], ["token", "list"]])
def test_a_database_to_change_is_refused_beside_a_lock_holder_and_left_as_it_is(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: str, argv: list[str]
) -> None:
    path = database(tmp_path)
    if kind != "fresh":
        build_db_behind(path, kind)
    before = path.read_bytes() if kind != "fresh" else None
    piped(monkeypatch, PASSWORD + "\n")
    with held_elsewhere(path):
        assert cli.main([*argv, "--password-stdin"] if argv[0] == "user" else argv) == 2
    assert (path.read_bytes() if path.exists() else None) == before
    assert "needs its schema created or upgraded" in server_log(tmp_path)


@pytest.mark.parametrize("kind", [*BEHIND_KINDS, "fresh"])
def test_a_database_to_change_is_upgraded_when_the_lock_is_free_and_the_lock_freed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: str
) -> None:
    path = database(tmp_path)
    if kind != "fresh":
        build_db_behind(path, kind)
    assert create(monkeypatch) == 0
    assert users(tmp_path) == [("owner",)]
    assert rows(path, "SELECT version_num FROM alembic_version") == [("0004",)]
    with held_elsewhere(path):
        assert cli.main(["token", "list"]) == 0
