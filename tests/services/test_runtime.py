# Standard library
from pathlib import Path

# Internal
from tests.conftest import FakeClock
from tests.support import restored_logging, serve


def test_closing_the_runtime_stops_the_worker_and_closes_every_client(
    tmp_path: Path, clock: FakeClock
) -> None:
    with restored_logging(), serve(tmp_path, clock) as running:
        runtime = running.runtime
        images, client = runtime.images, runtime.client
        assert not images._http.is_closed and not client._http.is_closed
        running.http.put("/api/v1/settings/nhentai-api-key", json={"key": "k"})
        retired = client
        client = runtime.client
    assert images._http.is_closed
    assert client._http.is_closed and retired._http.is_closed
    assert runtime.worker.run_next() is False  # stopped: claims nothing more
