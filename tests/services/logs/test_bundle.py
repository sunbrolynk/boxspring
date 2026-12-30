# Standard library
import io
import os
import stat
import zipfile
from pathlib import Path

# Third party
import pytest

# Internal
from app.core.logging import set_redacted_values
from app.db.adopt import prepare_database
from app.services.logs import bundle
from app.services.logs.bundle import (
    BundleRefusedError,
    account_counts,
    chosen,
    host_class,
    summary,
    write_bundle,
)
from app.services.logs.names import LogNotFoundError
from tests.core.logging.test_format import HIDDEN, SENTINEL_CONFIGURED, SENTINEL_TEXT
from tests.services.logs.test_reader import write
from tests.support import settings_for

# Written out, not imported: a changed cap must fail these tests.
CAP = 50 * 1024 * 1024
ZONE = {"name": "Asia/Tokyo", "source": "stored"}
SUMMARY_KEYS = [
    "stored settings",
    "version",
    "python",
    "os",
    "timezone",
    "LIBRARY_SPLIT",
    "CIRCUMVENT_LOAD_BALANCER",
    "CLEANUP_TEMPORARY_FILES",
    "DEBUG",
    "FOLLOW_FOLDER_SYMLINKS",
    "ACCESS_LOG",
    "api key set",
    "accounts",
    "accounts with two-factor sign-in",
    "ALLOWED_HOSTS entries",
    "TRUSTED_PROXIES entries",
    "HOST",
]


@pytest.fixture
def logs(tmp_path: Path) -> Path:
    folder = tmp_path / "log"
    write(folder, "server.log", "[t] INFO    app.x: server line\n")
    write(folder, "security.log", "[t] INFO    app.auth: signed in\n")
    write(folder, "runs/3.log", "[t] INFO    app.runs: run line\n")
    return folder


def entries(path: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(path) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def names_of(*paths: str) -> list[str]:
    return [name.relpath for name in chosen(list(paths), False)]


def test_a_bundle_is_server_log_and_the_summary_by_default(logs: Path, tmp_path: Path) -> None:
    out = tmp_path / "out.zip"
    total = write_bundle(logs, out, chosen([], False), "facts\n")
    assert entries(out) == {
        "server.log": b"[t] INFO    app.x: server line\n",
        "summary.txt": b"facts\n",
    }
    assert total == len(b"[t] INFO    app.x: server line\n")


def test_the_zip_is_owner_only_and_every_entry_has_a_fixed_time_and_mode(
    logs: Path, tmp_path: Path
) -> None:
    out = tmp_path / "out.zip"
    write_bundle(logs, out, chosen(["runs/3.log"], True), "facts\n")
    if os.name == "posix":
        assert stat.S_IMODE(out.stat().st_mode) == 0o600
    with zipfile.ZipFile(out) as archive:
        infos = archive.infolist()
    assert [info.filename for info in infos] == [
        "server.log",
        "runs/3.log",
        "security.log",
        "summary.txt",
    ]
    for info in infos:
        assert info.date_time == (1980, 1, 1, 0, 0, 0)
        assert info.external_attr == 0o600 << 16
        assert info.create_system == 3
        assert info.compress_type == zipfile.ZIP_DEFLATED


def test_security_log_goes_in_only_when_asked_for() -> None:
    assert names_of() == ["server.log"]
    assert [name.relpath for name in chosen([], True)] == ["server.log", "security.log"]
    for text in ("security.log", "security.log.2026-12-01"):
        with pytest.raises(BundleRefusedError, match="--include-security"):
            chosen([text], False)
    assert [name.relpath for name in chosen(["security.log.2026-12-01"], True)] == [
        "server.log",
        "security.log.2026-12-01",
        "security.log",
    ]


def test_included_names_are_allowlisted_and_each_goes_in_once() -> None:
    assert names_of("runs/3.log", "server.log", "runs/3.log", "server.log.1") == [
        "server.log",
        "runs/3.log",
        "server.log.1",
    ]
    for text in ("../db.sqlite", "2025-01-01.log", "runs/../server.log"):
        with pytest.raises(LogNotFoundError):
            chosen([text], False)


def test_an_existing_file_is_never_overwritten(logs: Path, tmp_path: Path) -> None:
    out = tmp_path / "out.zip"
    out.write_bytes(b"keep me")
    with pytest.raises(BundleRefusedError, match="already exists"):
        write_bundle(logs, out, chosen([], False), "facts\n")
    assert out.read_bytes() == b"keep me"


def test_a_link_where_the_zip_goes_is_not_followed(logs: Path, tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.write_bytes(b"keep me")
    out = tmp_path / "out.zip"
    out.symlink_to(target)
    with pytest.raises(BundleRefusedError, match="already exists"):
        write_bundle(logs, out, chosen([], False), "facts\n")
    assert target.read_bytes() == b"keep me"


def test_the_zip_is_never_written_inside_the_log_folder(logs: Path, tmp_path: Path) -> None:
    (tmp_path / "into-logs").symlink_to(logs)
    for out in (
        logs / "out.zip",
        logs / "runs" / "out.zip",
        tmp_path / "elsewhere" / ".." / "log" / "out.zip",
        tmp_path / "into-logs" / "out.zip",
    ):
        with pytest.raises(BundleRefusedError, match="inside the log folder"):
            write_bundle(logs, out, chosen([], False), "facts\n")
    assert sorted(path.name for path in logs.iterdir()) == ["runs", "security.log", "server.log"]
    beside = tmp_path / "log-beside.zip"
    write_bundle(logs, beside, chosen([], False), "facts\n")
    assert beside.exists()


def sized(folder: Path, relpath: str, size: int) -> None:
    path = folder / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as file:
        file.seek(size - 1)
        file.write(b"\n")


def test_logs_over_50_mib_are_refused_before_anything_is_written(
    logs: Path, tmp_path: Path
) -> None:
    sized(logs, "server.log", CAP - 10)
    sized(logs, "runs/3.log", 11)
    out = tmp_path / "out.zip"
    with pytest.raises(BundleRefusedError, match=f"{CAP + 1} bytes"):
        write_bundle(logs, out, chosen(["runs/3.log"], False), "facts\n")
    assert not out.exists()


def test_logs_of_exactly_50_mib_are_bundled(logs: Path, tmp_path: Path) -> None:
    sized(logs, "server.log", CAP - 10)
    sized(logs, "runs/3.log", 10)
    out = tmp_path / "out.zip"
    assert write_bundle(logs, out, chosen(["runs/3.log"], False), "facts\n") == CAP
    with zipfile.ZipFile(out) as archive:
        assert archive.getinfo("server.log").file_size == CAP - 10


def test_the_cap_constant_is_the_contract() -> None:
    assert bundle.MAX_INPUT_BYTES == CAP


def test_a_missing_file_is_refused_and_writes_nothing(logs: Path, tmp_path: Path) -> None:
    out = tmp_path / "out.zip"
    with pytest.raises(LogNotFoundError):
        write_bundle(logs, out, chosen(["runs/9.log"], False), "facts\n")
    assert not out.exists()


def test_a_zip_that_fails_part_way_is_removed(
    logs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(_text: str) -> str:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(bundle, "redact", broken)
    out = tmp_path / "out.zip"
    with pytest.raises(OSError, match="No space"):
        write_bundle(logs, out, chosen([], False), "facts\n")
    assert not out.exists()


def test_old_unredacted_lines_lose_their_secrets_on_the_way_in(logs: Path, tmp_path: Path) -> None:
    set_redacted_values([SENTINEL_CONFIGURED])
    old = f"[t] INFO    app.old: {SENTINEL_TEXT}\n\t{SENTINEL_TEXT}\n"
    write(logs, "server.log", old)
    write(logs, "runs/3.log", f"plain {SENTINEL_CONFIGURED} at the start\n")
    write(logs, "security.log", old)
    out = tmp_path / "out.zip"
    write_bundle(logs, out, chosen(["runs/3.log"], True), "facts\n")
    raw = out.read_bytes()
    found = entries(out)
    for name in ("server.log", "runs/3.log", "security.log"):
        for value in HIDDEN:
            assert value.encode() not in found[name], (name, value)
            assert value.encode() not in raw
    assert found["server.log"].count(b"\n") == 2
    assert found["runs/3.log"] == b"plain *** at the start\n"


def test_lines_without_secrets_and_bytes_that_are_not_utf8_go_in_unchanged(
    logs: Path, tmp_path: Path
) -> None:
    body = b"[t] INFO    app.x: caf\xe9 \xff\xfe and \\x1b kept\n\tsecond\r\n"
    (logs / "server.log").write_bytes(body)
    out = tmp_path / "out.zip"
    write_bundle(logs, out, chosen([], False), "facts\n")
    assert entries(out)["server.log"] == body


def test_only_the_bytes_there_when_opened_go_in(
    logs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(logs, "server.log", "[t] INFO    app.x: whole\n[t] INFO    app.x: half")
    out = tmp_path / "out.zip"
    real = bundle._copy_redacted

    def grows(handle: io.BufferedReader, size: int, entry: io.BufferedWriter) -> None:
        with (logs / "server.log").open("ab") as file:
            file.write(b" written later\n[t] INFO    app.x: later\n")
        real(handle, size, entry)

    monkeypatch.setattr(bundle, "_copy_redacted", grows)
    write_bundle(logs, out, chosen([], False), "facts\n")
    assert entries(out)["server.log"] == b"[t] INFO    app.x: whole\n"


@pytest.mark.parametrize(
    "cut", [len("[t] INFO    app.old: SENTINELconf"), None], ids=["mid", "end"]
)
def test_a_line_cut_inside_a_secret_never_goes_in(cut: int | None) -> None:
    set_redacted_values([SENTINEL_CONFIGURED])
    whole = b"[t] INFO    app.x: before\n"
    secret = f"[t] INFO    app.old: {SENTINEL_CONFIGURED}".encode()
    size = len(whole) + (len(secret) if cut is None else cut)
    entry = io.BytesIO()
    bundle._copy_redacted(io.BytesIO(whole + secret + b" tail\n"), size, entry)
    assert entry.getvalue() == whole


@pytest.mark.parametrize(
    ("host", "kind"),
    [
        ("127.0.0.1", "loopback"),
        ("localhost", "loopback"),
        ("::1", "loopback"),
        ("0.0.0.0", "any"),
        ("::", "any"),
        ("[::]", "any"),
        ("192.168.1.20", "LAN"),
        ("box.example", "LAN"),
    ],
)
def test_host_is_described_by_its_class_only(host: str, kind: str) -> None:
    assert host_class(host) == kind


def facts(text: str) -> dict[str, str]:
    return dict(line.split(": ", 1) for line in text.split("\n") if line)


def test_the_summary_holds_the_listed_facts_and_no_path_user_or_host_value(
    tmp_path: Path,
) -> None:
    root = tmp_path / "someuserhome"
    settings = settings_for(
        root,
        HOST="10.20.30.40",
        ALLOWED_HOSTS="boxhost.example,other.example",
        TRUSTED_PROXIES="10.9.8.7",
        LIBRARY_SPLIT="1000",
        NHENTAI_API_KEY=SENTINEL_CONFIGURED,
        DEBUG="true",
    )
    text = summary(settings, ZONE, (1, 1))
    found = facts(text)
    assert list(found) == SUMMARY_KEYS
    assert found["timezone"] == "Asia/Tokyo (from stored)"
    assert found["LIBRARY_SPLIT"] == "1000"
    assert (found["DEBUG"], found["CIRCUMVENT_LOAD_BALANCER"]) == ("true", "false")
    assert found["api key set"] == "yes"
    assert (found["accounts"], found["accounts with two-factor sign-in"]) == ("1", "1")
    assert (found["ALLOWED_HOSTS entries"], found["TRUSTED_PROXIES entries"]) == ("2", "1")
    assert found["HOST"] == "LAN"
    for value in (
        "someuserhome",
        str(tmp_path),
        "10.20.30.40",
        "boxhost.example",
        "10.9.8.7",
        SENTINEL_CONFIGURED,
        os.sep + "log",
    ):
        assert value not in text


def test_a_database_not_read_is_said_and_what_it_holds_is_unknown(tmp_path: Path) -> None:
    found = facts(summary(settings_for(tmp_path), ZONE, None))
    assert found["stored settings"] == (
        "not read; the values below come from the environment and config file only"
    )
    assert found["api key set"] == "unknown"
    keyed = facts(summary(settings_for(tmp_path, NHENTAI_API_KEY="x" * 12), ZONE, None))
    assert keyed["api key set"] == "yes"
    assert (found["accounts"], found["accounts with two-factor sign-in"]) == (
        "unknown",
        "unknown",
    )
    assert found["HOST"] == "loopback"


def test_account_counts_count_accounts_and_those_with_two_factor(tmp_path: Path) -> None:
    engine = prepare_database(tmp_path / "db.sqlite")
    try:
        assert account_counts(engine) == (0, 0)
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "INSERT INTO app_user (username, username_key, password_hash, password_changed_at, "
                "created_at, updated_at) VALUES ('a', 'a', 'x', 't', 't', 't'), ('b', 'b', 'x', 't', 't', 't')"
            )
            connection.exec_driver_sql("UPDATE app_user SET totp_secret = 'x' WHERE username = 'b'")
        assert account_counts(engine) == (2, 1)
    finally:
        engine.dispose()


def test_a_database_that_was_read_says_so_and_no_key_is_no(tmp_path: Path) -> None:
    found = facts(summary(settings_for(tmp_path), ZONE, (0, 0)))
    assert (found["stored settings"], found["api key set"]) == ("read", "no")


def test_a_zip_through_a_link_loop_is_refused(logs: Path, tmp_path: Path) -> None:
    (tmp_path / "loop").symlink_to(tmp_path / "loop")
    with pytest.raises(BundleRefusedError, match="symlink loop"):
        write_bundle(logs, tmp_path / "loop" / "out.zip", chosen([], False), "facts\n")
