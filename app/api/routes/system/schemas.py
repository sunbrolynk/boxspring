"""The system answer."""

# Standard library
from typing import Literal

# Third party
from pydantic import Field

# Internal
from app.api.schemas import Answer
from app.services.nhentai.client import KeyState
from app.services.settings import Source


class TimeZone(Answer):
    """The zone log lines are written in; source is system whenever the system's zone is used."""

    name: str
    source: Literal["system"] | Source
    utc_offset: str


class SystemInfo(Answer):
    version: str
    log_dir: str
    uptime_seconds: int
    # The service hands over the word; strict would want the enum itself.
    nhentai_key_state: KeyState = Field(strict=False)
    timezone: TimeZone
