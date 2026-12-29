"""The password change body."""

# Third party
from pydantic import BaseModel, ConfigDict, Field, StrictStr


class PasswordBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    current_password: StrictStr = Field(max_length=1024)
    new_password: StrictStr = Field(max_length=1024)
