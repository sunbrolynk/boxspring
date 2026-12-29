"""The first account's body: the one-time code, a username and a password."""

# Third party
from pydantic import BaseModel, ConfigDict, Field, StrictStr


class SetupBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: StrictStr = Field(max_length=64)
    username: StrictStr = Field(max_length=256)
    password: StrictStr = Field(max_length=1024)
