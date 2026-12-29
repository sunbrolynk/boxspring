"""The login body; code is the two-factor or recovery code, sent with the password."""

# Third party
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr

# Internal
from app.api.schemas import CODE_MAX, PASSWORD_BODY_MAX


class LoginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: StrictStr = Field(max_length=256)
    password: StrictStr = Field(max_length=PASSWORD_BODY_MAX)
    remember: StrictBool = False
    code: StrictStr | None = Field(default=None, max_length=CODE_MAX)
