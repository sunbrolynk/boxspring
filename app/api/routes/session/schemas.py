"""The login body."""

# Third party
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr


class LoginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: StrictStr = Field(max_length=256)
    password: StrictStr = Field(max_length=1024)
    remember: StrictBool = False
