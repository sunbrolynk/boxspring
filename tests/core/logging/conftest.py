# Standard library
from collections.abc import Iterator
from pathlib import Path

# Third party
import pytest

# Internal
from tests.support import restored_logging


@pytest.fixture(autouse=True)
def restore_logging() -> Iterator[None]:
    with restored_logging():
        yield


def lines(path: Path) -> list[str]:
    """The physical lines of a log file, empty when it was never written."""
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []
