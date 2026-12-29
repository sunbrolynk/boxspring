# Standard library
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace

# Third party
import pytest

# Internal
from app.services.library import pages
from app.services.library.pages import Pause, download_pages
from app.services.nhentai.client import ImageClient
from tests.conftest import FakeClock, image_bytes

CDN = ["https://i1.nhentai.net", "https://i2.nhentai.net", "https://i3.nhentai.net"]
MEDIA = 1563073


@pytest.fixture(autouse=True)
def servers_in_given_order(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """random.sample returns the servers unshuffled; the list counts the calls."""
    calls: list[int] = []

    def sample(population: Sequence[str], k: int) -> list[str]:
        calls.append(k)
        return list(population)[:k]

    monkeypatch.setattr(pages, "random", SimpleNamespace(sample=sample))
    return calls


def run(
    images: ImageClient,
    work: Path,
    exts: list[str],
    *,
    clock: FakeClock,
    cdn: list[str] = CDN,
    circumvent: bool = False,
    workers: int = 3,
    pause: Pause | None = None,
) -> list[str]:
    return download_pages(
        images,
        gallery_id=300000,
        media_id=MEDIA,
        page_exts=exts,
        work=work,
        cdn_servers=cdn,
        circumvent_load_balancer=circumvent,
        workers=workers,
        pause=pause or Pause(clock.sleep, clock),
    )


def page_url(server: str, number: int, ext: str = "jpg") -> str:
    return f"{server}/galleries/{MEDIA}/{number}.{ext}"


def served(number: int, ext: str = "jpg") -> bytes:
    return image_bytes(ext, f"/galleries/{MEDIA}/{number}.{ext}")
