# Standard library
import logging
from collections.abc import Iterator
from pathlib import Path

# Third party
import pytest

# Internal
from tests.conftest import FakeClock
from tests.support import Server, restored_logging, serve


@pytest.fixture
def server(tmp_path: Path, clock: FakeClock, caplog: pytest.LogCaptureFixture) -> Iterator[Server]:
    caplog.set_level(logging.INFO)
    with restored_logging(), serve(tmp_path, clock) as running:
        yield running
