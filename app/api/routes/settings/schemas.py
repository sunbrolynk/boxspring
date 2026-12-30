"""The API key body and the settings answers."""

# Standard library
from typing import Any

# Third party
from pydantic import BaseModel, ConfigDict, Field, StrictStr

# Internal
from app.api.schemas import Answer
from app.services.nhentai.client import KeyState
from app.services.settings import Source


class ApiKeyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: StrictStr


class SettingsState(Answer):
    """Every stored setting by name, the API key only as nhentai_api_key_set, and where each
    value came from.
    """

    values: dict[str, Any]
    sources: dict[str, Source]


class ApiKeyState(Answer):
    """Whether a key is set and what nhentai said about it; never the key."""

    nhentai_api_key_set: bool
    source: Source
    # The service hands over the word; strict would want the enum itself.
    key_state: KeyState = Field(strict=False)
