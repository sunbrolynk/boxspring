"""A run's log file, found from its integer id only, never from a stored path."""

# Standard library
from pathlib import Path

# Internal
from app.core.files import remove_regular

MAX_READ_BYTES = 1024 * 1024


def run_log_files(log_dir: Path, run_id: int) -> list[Path]:
    """The rotated file first, then the current one, as a reader walks them."""
    current = log_dir / "runs" / f"{int(run_id)}.log"
    return [current.with_name(current.name + ".1"), current]


def read_run_log(log_dir: Path, run_id: int, offset: int) -> tuple[bytes, int] | None:
    """Up to MAX_READ_BYTES from offset across .1 then the current file, and the next offset.

    None when neither file exists. Each file is opened, read and closed here, so no handle
    stays open to block a rotation.
    """
    files = [path for path in run_log_files(log_dir, run_id) if path.is_file()]
    if not files:
        return None
    chunks: list[bytes] = []
    skip = offset
    wanted = MAX_READ_BYTES
    for path in files:
        with path.open("rb") as handle:
            size = handle.seek(0, 2)
            if skip >= size:
                skip -= size
                continue
            handle.seek(skip)
            chunk = handle.read(wanted)
        skip = 0
        chunks.append(chunk)
        wanted -= len(chunk)
        if wanted <= 0:
            break
    data = b"".join(chunks)
    return data, offset + len(data)


def remove_run_log(log_dir: Path, run_id: int) -> None:
    for path in run_log_files(log_dir, run_id):
        remove_regular(path)
