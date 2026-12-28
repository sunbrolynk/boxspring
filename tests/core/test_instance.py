# Standard library
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

# Third party
import pytest

# Internal
from app.core.instance import LOCKED_MESSAGE, InstanceLockedError, instance_lock

ROOT = Path(__file__).resolve().parents[2]
HOLDER = (
    "import sys\n"
    "from pathlib import Path\n"
    "from app.core.instance import instance_lock\n"
    "with instance_lock(Path(sys.argv[1])):\n"
    "    print('held', flush=True)\n"
    "    sys.stdin.read()\n"
)


@contextmanager
def held_elsewhere(database: Path) -> Iterator[subprocess.Popen[str]]:
    """Another process holding the instance lock of database until the block ends."""
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(database)],
        cwd=ROOT,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert holder.stdout is not None and holder.stdin is not None
    try:
        assert holder.stdout.readline() == "held\n"
        yield holder
    finally:
        holder.stdin.close()
        holder.wait(timeout=10)
        holder.stdout.close()


def test_a_second_process_is_refused_at_once_with_the_message(tmp_path: Path) -> None:
    database = tmp_path / "db" / "db.sqlite"
    with held_elsewhere(database):
        with pytest.raises(InstanceLockedError) as refused:
            with instance_lock(database):
                pytest.fail("the lock was taken twice")
    assert str(refused.value) == LOCKED_MESSAGE
    assert "queue the job through the API" in LOCKED_MESSAGE
    assert (tmp_path / "db" / "db.sqlite.lock").is_file()
    assert not database.exists()


def test_the_lock_is_free_again_once_its_holder_ends(tmp_path: Path) -> None:
    database = tmp_path / "db.sqlite"
    with held_elsewhere(database):
        pass
    with instance_lock(database):
        pass


def test_the_lock_is_released_when_the_block_ends_even_on_error(tmp_path: Path) -> None:
    database = tmp_path / "db.sqlite"
    with pytest.raises(RuntimeError), instance_lock(database):
        raise RuntimeError("the run broke")
    with held_elsewhere(database):
        pass


def test_two_databases_have_two_locks(tmp_path: Path) -> None:
    with held_elsewhere(tmp_path / "one.sqlite"), instance_lock(tmp_path / "two.sqlite"):
        pass
