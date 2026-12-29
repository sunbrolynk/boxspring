# Standard library
import logging
import os
import stat
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

# Third party
import pytest
from sqlalchemy import Engine

# Internal
from app.db.adopt import prepare_database
from app.services.auth import accounts, credentials, setup
from app.services.auth.accounts import Client
from app.services.auth.errors import SetupClosedError, SetupCodeError, ThrottledError
from app.services.auth.throttle import Throttle
from tests.conftest import FakeClock
from tests.services.auth.conftest import spend_sign_in_budget, sql
from tests.services.auth.test_accounts_edge_cases import Counted
from tests.support import OWNER, OWNER_PASSWORD, cheap_owner_hash

CLIENT = Client("192.0.2.30")


@pytest.fixture
def empty(tmp_path: Path, cheap_scrypt: None) -> Iterator[Engine]:
    """A database with no account yet."""
    built = prepare_database(tmp_path / "db" / "db.sqlite")
    try:
        yield built
    finally:
        built.dispose()


def database_path(engine: Engine) -> Path:
    assert engine.url.database is not None
    return Path(engine.url.database)


def code_of(engine: Engine) -> str:
    return setup.setup_path(database_path(engine)).read_text(encoding="ascii").strip()


def claim(
    engine: Engine, digest: bytes | None, code: str, throttle: Throttle, username: str = OWNER
) -> str:
    return setup.claim(
        engine,
        digest,
        throttle,
        code,
        username,
        OWNER_PASSWORD,
        database_path=database_path(engine),
        client=CLIENT,
    )


def test_the_code_file_is_owner_only_and_made_exclusively_without_following_links(
    empty: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[int] = []
    real = os.open

    def spy(path: Any, flags: int, mode: int = 0o777) -> int:
        opened.append(flags)
        return real(path, flags, mode)

    monkeypatch.setattr(os, "open", spy)
    assert setup.write_setup_code(empty, database_path(empty)) is not None
    path = setup.setup_path(database_path(empty))
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    [flags] = opened
    for flag in (os.O_CREAT, os.O_EXCL, os.O_WRONLY, os.O_NOFOLLOW):
        assert flags & flag == flag
    code = code_of(empty)
    assert len(code) == 20 and set(code) <= set(setup.CODE_ALPHABET)


def test_a_file_appearing_after_the_old_one_went_is_never_written_into(
    empty: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = setup.setup_path(database_path(empty))
    path.write_text("planted\n", encoding="ascii")
    monkeypatch.setattr(setup, "remove_regular", lambda _path: None)
    with pytest.raises(FileExistsError):
        setup.write_setup_code(empty, database_path(empty))
    assert path.read_text(encoding="ascii") == "planted\n"


def test_a_symlink_where_the_code_goes_is_refused_and_its_target_untouched(
    empty: Engine, tmp_path: Path
) -> None:
    target = tmp_path / "elsewhere.txt"
    target.write_text("keep me\n", encoding="ascii")
    setup.setup_path(database_path(empty)).symlink_to(target)
    with pytest.raises(FileExistsError):
        setup.write_setup_code(empty, database_path(empty))
    assert target.read_text(encoding="ascii") == "keep me\n"


def test_every_start_without_an_account_writes_a_new_code(empty: Engine) -> None:
    first = setup.write_setup_code(empty, database_path(empty))
    first_code = code_of(empty)
    second = setup.write_setup_code(empty, database_path(empty))
    assert first != second and first_code != code_of(empty)


def test_with_an_account_no_code_is_written_and_a_stale_one_goes(empty: Engine) -> None:
    setup.write_setup_code(empty, database_path(empty))
    accounts.insert_first_account(empty, OWNER, cheap_owner_hash(), via="test")
    assert setup.write_setup_code(empty, database_path(empty)) is None
    assert not setup.setup_path(database_path(empty)).exists()


def test_the_log_names_the_file_never_the_code(
    empty: Engine, caplog: pytest.LogCaptureFixture, clock: FakeClock
) -> None:
    caplog.set_level(logging.DEBUG)
    digest = setup.write_setup_code(empty, database_path(empty))
    code = code_of(empty)
    with pytest.raises(SetupCodeError):
        claim(empty, digest, code[::-1], Throttle(clock))
    claim(empty, digest, code, Throttle(clock))
    assert f"setup code written path={setup.setup_path(database_path(empty))}" in caplog.text
    assert code not in caplog.text and code[::-1] not in caplog.text


def test_a_right_code_creates_the_account_signs_it_in_and_removes_the_file(
    empty: Engine, clock: FakeClock
) -> None:
    digest = setup.write_setup_code(empty, database_path(empty))
    # Typed loosely: lower case, grouped with dashes and spaces.
    code = code_of(empty)
    typed = f" {code[:5].lower()}-{code[5:10]} {code[10:]} "
    secret = claim(empty, digest, typed, Throttle(clock))
    caller = credentials.resolve(empty, secret, "session")
    assert caller is not None and caller.username == OWNER
    assert not setup.setup_path(database_path(empty)).exists()
    with pytest.raises(SetupClosedError):
        claim(empty, digest, code, Throttle(clock), username="second")


def test_a_wrong_code_is_refused_and_counts_against_the_address(
    empty: Engine, clock: FakeClock
) -> None:
    digest = setup.write_setup_code(empty, database_path(empty))
    throttle = Throttle(clock)
    for _ in range(10):
        with pytest.raises(SetupCodeError):
            claim(empty, digest, "A" * 20, throttle)
    with pytest.raises(ThrottledError):
        claim(empty, digest, code_of(empty), throttle)
    assert sql(empty, "SELECT count(*) FROM app_user") == [(0,)]
    clock.now += 60
    claim(empty, digest, code_of(empty), throttle)


def test_a_wrong_code_spends_the_sign_in_budget(
    empty: Engine, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    digest = setup.write_setup_code(empty, database_path(empty))
    throttle = Throttle(clock)
    for spent in (0, 9):
        spend_sign_in_budget(spent)
        caplog.clear()
        with pytest.raises(SetupCodeError):
            claim(empty, digest, "A" * 20, throttle)
        logged = [r.getMessage() for r in caplog.records]
        assert logged == (
            ["setup claim refused reason=wrong_code ip=192.0.2.30"] if spent == 0 else []
        )


@pytest.mark.parametrize(
    "form",
    [
        "{0}{1}{2}{3}",
        "{0}-{1}-{2}-{3}",
        "{0}\t{1}\t{2}\t{3}",
        "{0}{1}\n{2}{3}\n",
        " {0}- {1}\t-{2} {3} ",
    ],
)
def test_the_setup_code_is_taken_in_any_case_grouped_by_whitespace_or_dashes(
    empty: Engine, clock: FakeClock, form: str
) -> None:
    digest = setup.write_setup_code(empty, database_path(empty))
    code = code_of(empty).lower()
    typed = form.format(code[:5], code[5:10], code[10:15], code[15:])
    claim(empty, digest, typed, Throttle(clock))
    assert sql(empty, "SELECT username FROM app_user") == [(OWNER,)]


def test_a_setup_code_one_letter_off_is_refused_and_counted_however_it_is_typed(
    empty: Engine, clock: FakeClock
) -> None:
    digest = setup.write_setup_code(empty, database_path(empty))
    code = code_of(empty)
    wrong = ("B" if code[0] == "A" else "A") + code[1:]
    throttle = Counted(clock)
    with pytest.raises(SetupCodeError):
        claim(empty, digest, f"{wrong[:10].lower()}-{wrong[10:]}", throttle)
    assert throttle.counted == 1
    assert sql(empty, "SELECT count(*) FROM app_user") == [(0,)]


def test_with_no_code_to_claim_setup_is_closed(empty: Engine, clock: FakeClock) -> None:
    with pytest.raises(SetupClosedError):
        claim(empty, None, "ANYTHING", Throttle(clock))


def test_two_claims_racing_past_the_code_check_create_exactly_one_account(
    empty: Engine, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    digest = setup.write_setup_code(empty, database_path(empty))
    code = code_of(empty)
    both_checked = threading.Barrier(2, timeout=10)
    real = accounts.insert_first_account

    def together(*args: Any, **options: Any) -> int:
        both_checked.wait()
        return real(*args, **options)

    monkeypatch.setattr(accounts, "insert_first_account", together)
    outcomes: list[str] = []
    throttle = Throttle(clock)

    def attempt(username: str) -> None:
        try:
            claim(empty, digest, code, throttle, username=username)
            outcomes.append("won")
        except SetupClosedError:
            outcomes.append("closed")

    threads = [threading.Thread(target=attempt, args=(name,)) for name in ("first", "second")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert sorted(outcomes) == ["closed", "won"]
    assert sql(empty, "SELECT count(*) FROM app_user") == [(1,)]
    assert sql(empty, "SELECT count(*) FROM app_token") == [(1,)]
