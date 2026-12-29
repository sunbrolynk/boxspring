# Standard library
import logging
from collections.abc import Iterator
from pathlib import Path

# Third party
import pytest

# Internal
from tests.conftest import FakeClock
from tests.support import Server, cheap_owner_hash, restored_logging, serve


@pytest.fixture
def server(tmp_path: Path, clock: FakeClock, caplog: pytest.LogCaptureFixture) -> Iterator[Server]:
    caplog.set_level(logging.INFO)
    with restored_logging(), serve(tmp_path, clock) as running:
        yield running


@pytest.fixture
def browser(
    tmp_path: Path, clock: FakeClock, caplog: pytest.LogCaptureFixture, cheap_scrypt: None
) -> Iterator[Server]:
    """A server whose client sends no credential unless told to, like a browser before login."""
    caplog.set_level(logging.INFO)
    with restored_logging(), serve(tmp_path, clock) as running:
        running.sql("UPDATE app_user SET password_hash = ?", cheap_owner_hash())
        del running.http.headers["Authorization"]
        yield running
