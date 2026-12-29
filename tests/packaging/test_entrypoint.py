"""packaging/entrypoint.sh under /bin/sh, with fake id and setpriv first on PATH.

The fake setpriv records each call's arguments and umask; for the writable checks it fails
the folders listed in its `fail` file, and the final call is recorded instead of run. The
fake record command stands in for the app on the path that runs it directly.
"""

# Standard library
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

# Third party
import pytest

# Internal
from tests.scripts.support import clean_env, write_executable

pytestmark = pytest.mark.skipif(os.name != "posix", reason="the entrypoint is a POSIX sh script")

ENTRYPOINT = Path(__file__).resolve().parents[2] / "packaging" / "entrypoint.sh"
FOLDERS = ("/app/config", "/app/db", "/app/hentai", "/app/log")
SERVE = ("python", "-m", "app.cli", "serve")
SEP = "\036"
BAD_ID = (
    "entrypoint: PUID and PGID must be whole numbers from 1 to 2147483646"
    " without leading zeros, not '{}'\n"
)
BAD_UMASK = "entrypoint: UMASK must be 3 or 4 octal digits, for example 022\n"
# Different from every UMASK tested, so a umask the script never set shows up.
INHERITED_UMASK = 0o077

ID = """#!/bin/sh
[ "$1" = -u ] || exit 64
cat "$(dirname "$0")/uid"
"""
SETPRIV = f"""#!/bin/sh
here=$(dirname "$0")
umask >> "$here/umasks"
printf '%s{SEP}' "$@" >> "$here/calls"
printf '\\n' >> "$here/calls"
while [ "$1" != -- ]; do shift; done
shift
if [ "$1" = test ] && grep -qxF -- "$3" "$here/fail"; then
    exit 1
fi
exit 0
"""
RECORD = f"""#!/bin/sh
here=$(dirname "$0")
umask >> "$here/umasks"
printf '%s{SEP}' "$@" >> "$here/ran"
printf '\\n' >> "$here/ran"
"""


@dataclass
class Result:
    code: int
    stderr: str
    calls: list[list[str]]
    ran: list[list[str]]
    umasks: list[str]


def lines(path: Path) -> list[str]:
    # split, not splitlines: splitlines also breaks on the record separator.
    return path.read_text().split("\n")[:-1]


def records(path: Path) -> list[list[str]]:
    return [line.split(SEP)[:-1] for line in lines(path)]


def start(
    tmp_path: Path,
    *command: str,
    uid: str = "0",
    fail: tuple[str, ...] = (),
    **settings: str,
) -> Result:
    fakes = tmp_path / "fakes"
    write_executable(fakes / "id", ID)
    write_executable(fakes / "setpriv", SETPRIV)
    write_executable(fakes / "record", RECORD)
    (fakes / "uid").write_text(uid + "\n")
    (fakes / "fail").write_text("".join(f"{folder}\n" for folder in fail))
    # Made now, so a UMASK of 777 cannot leave the fakes unable to append to them.
    for name in ("calls", "ran", "umasks"):
        (fakes / name).write_text("")
    env = {k: v for k, v in clean_env().items() if k not in ("PUID", "PGID", "UMASK")}
    env["PATH"] = f"{fakes}{os.pathsep}{os.environ['PATH']}"
    env.update(settings)
    done = subprocess.run(
        ["/bin/sh", str(ENTRYPOINT), *(command or SERVE)],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        umask=INHERITED_UMASK,
    )
    return Result(
        done.returncode,
        done.stderr,
        records(fakes / "calls"),
        records(fakes / "ran"),
        lines(fakes / "umasks"),
    )


def check(folder: str, puid: str = "1000", pgid: str = "1000") -> list[str]:
    test = ["test", "-w", folder, "-a", "-x", folder]
    return [f"--reuid={puid}", f"--regid={pgid}", "--clear-groups", "--", *test]


def final(*command: str, puid: str = "1000", pgid: str = "1000") -> list[str]:
    return [f"--reuid={puid}", f"--regid={pgid}", "--clear-groups", "--", *(command or SERVE)]


def assert_refused(result: Result, stderr: str) -> None:
    assert result.code == 2
    assert result.stderr.startswith("entrypoint: ")
    assert "Illegal number" not in result.stderr
    assert result.stderr == stderr
    assert not any(call[4:] == list(SERVE) for call in result.calls)


@pytest.mark.parametrize("name", ["PUID", "PGID"])
@pytest.mark.parametrize("value", ["1", "2147483646", "1000000000"])
def test_an_id_inside_the_range_drops_root_to_it(tmp_path: Path, name: str, value: str) -> None:
    result = start(tmp_path, **{name: value})
    ids = {"puid": value} if name == "PUID" else {"pgid": value}
    assert (result.code, result.stderr) == (0, "")
    assert result.calls == [check(folder, **ids) for folder in FOLDERS] + [final(**ids)]


@pytest.mark.parametrize("name", ["PUID", "PGID"])
@pytest.mark.parametrize(
    "value",
    [
        pytest.param("0", id="root"),
        pytest.param("2147483647", id="past-the-top"),
        pytest.param("01000", id="leading-zero"),
        pytest.param("00", id="zeros"),
        pytest.param("-1", id="negative"),
        pytest.param("1e3", id="exponent"),
        pytest.param(" 1000", id="leading-space"),
        pytest.param("10a0", id="letter"),
        pytest.param("10000000000", id="11-digits"),
        pytest.param("1" + "0" * 29, id="30-digits"),
    ],
)
def test_an_id_outside_the_range_or_not_plain_digits_is_refused_before_any_setpriv(
    tmp_path: Path, name: str, value: str
) -> None:
    result = start(tmp_path, **{name: value})
    # The exact stderr also proves the shell never printed its own error, such as
    # "Illegal number" for a number too long for it to compare.
    assert_refused(result, BAD_ID.format(value))
    assert result.calls == []


@pytest.mark.parametrize("settings", [{}, {"PUID": "", "PGID": ""}], ids=["unset", "empty"])
def test_unset_or_empty_ids_fall_back_to_1000(tmp_path: Path, settings: dict[str, str]) -> None:
    result = start(tmp_path, **settings)
    assert (result.code, result.stderr) == (0, "")
    assert result.calls == [check(folder) for folder in FOLDERS] + [final()]


def test_puid_and_pgid_go_to_their_own_setpriv_options(tmp_path: Path) -> None:
    result = start(tmp_path, PUID="1001", PGID="1002")
    ids = {"puid": "1001", "pgid": "1002"}
    assert result.code == 0
    assert result.calls == [check(folder, **ids) for folder in FOLDERS] + [final(**ids)]


@pytest.mark.parametrize(
    ("value", "applied"),
    [
        (None, "0022"),
        ("", "0022"),
        ("022", "0022"),
        ("0022", "0022"),
        ("777", "0777"),
        ("027", "0027"),
    ],
)
def test_a_umask_of_3_or_4_octal_digits_is_applied_to_the_app(
    tmp_path: Path, value: str | None, applied: str
) -> None:
    settings = {} if value is None else {"UMASK": value}
    result = start(tmp_path, **settings)
    assert result.code == 0
    assert result.umasks == [applied] * (len(FOLDERS) + 1)


def test_the_umask_is_applied_when_started_unprivileged_too(tmp_path: Path) -> None:
    result = start(tmp_path, "record", uid="1000", UMASK="027")
    assert result.code == 0
    assert result.umasks == ["0027"]


@pytest.mark.parametrize("uid", ["0", "1000"])
@pytest.mark.parametrize("value", ["22", "00222", "088", "abc"])
def test_a_umask_that_is_not_3_or_4_octal_digits_is_refused(
    tmp_path: Path, uid: str, value: str
) -> None:
    result = start(tmp_path, "record", uid=uid, UMASK=value)
    assert_refused(result, BAD_UMASK)
    assert (result.calls, result.ran) == ([], [])


@pytest.mark.parametrize("folder", FOLDERS)
def test_a_volume_the_ids_cannot_write_stops_the_start_with_the_chown_hint(
    tmp_path: Path, folder: str
) -> None:
    result = start(tmp_path, fail=(folder,), PUID="1001", PGID="1002")
    ids = {"puid": "1001", "pgid": "1002"}
    assert_refused(
        result,
        f"entrypoint: {folder} is not writable by 1001:1002; on the host,"
        f" run chown -R 1001:1002 on the folder mounted at {folder}\n",
    )
    checked = FOLDERS[: FOLDERS.index(folder) + 1]
    assert result.calls == [check(each, **ids) for each in checked]


def test_every_volume_is_checked_once_in_order_before_the_app_starts(tmp_path: Path) -> None:
    result = start(tmp_path)
    assert result.code == 0
    assert result.calls == [check(folder) for folder in FOLDERS] + [final()]


def test_started_unprivileged_the_command_runs_directly_and_puid_is_ignored(
    tmp_path: Path,
) -> None:
    result = start(tmp_path, "record", "two words", "", uid="1000", PUID="abc", PGID="0")
    assert (result.code, result.stderr) == (0, "")
    assert result.calls == []
    assert result.ran == [["two words", ""]]


def test_as_root_the_command_runs_only_through_setpriv(tmp_path: Path) -> None:
    result = start(tmp_path, "record", "x")
    assert result.code == 0
    assert result.ran == []
    assert result.calls[-1] == final("record", "x")


def test_the_final_command_keeps_each_argument_intact(tmp_path: Path) -> None:
    result = start(tmp_path, "python", "-c", "print('two words')", "", "a  b")
    assert result.code == 0
    assert result.calls[-1] == final("python", "-c", "print('two words')", "", "a  b")
