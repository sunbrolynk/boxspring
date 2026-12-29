"""Time zones resolve from the tzdata package when the system has no zone database.

That is the Windows .exe and slim images: zoneinfo finds nothing on TZPATH and
falls back to the package.
"""

# Standard library
import sys
import zoneinfo
from collections.abc import Iterator
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# Third party
import pytest


@pytest.fixture
def no_system_zones() -> Iterator[None]:
    saved = zoneinfo.TZPATH
    zoneinfo.reset_tzpath(to=[])
    ZoneInfo.clear_cache()
    yield
    zoneinfo.reset_tzpath(to=saved)
    ZoneInfo.clear_cache()


@pytest.mark.usefixtures("no_system_zones")
@pytest.mark.parametrize(
    ("instant", "offset"),
    [
        (datetime(2026, 1, 15, 12), timedelta(hours=-5)),
        (datetime(2026, 7, 15, 12), timedelta(hours=-4)),
    ],
)
def test_zone_resolves_from_the_package_with_daylight_saving(
    instant: datetime, offset: timedelta
) -> None:
    assert instant.replace(tzinfo=ZoneInfo("America/New_York")).utcoffset() == offset


@pytest.mark.usefixtures("no_system_zones")
def test_zone_is_not_found_without_the_package(monkeypatch: pytest.MonkeyPatch) -> None:
    # Proves the fixture hides the system database, so the test above can only pass via the package.
    for name in [name for name in sys.modules if name.partition(".")[0] == "tzdata"]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setitem(sys.modules, "tzdata", None)
    with pytest.raises(ZoneInfoNotFoundError):
        ZoneInfo("America/New_York")
