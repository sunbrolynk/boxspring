"""The API key body."""

# Third party
from pydantic import BaseModel, ConfigDict, StrictStr


class ApiKeyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: StrictStr
