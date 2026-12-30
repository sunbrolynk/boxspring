"""The password change and two-factor bodies, and the two-factor answers."""

# Third party
from pydantic import BaseModel, ConfigDict, Field, StrictStr

# Internal
from app.api.schemas import CODE_MAX, PASSWORD_BODY_MAX, Answer


class PasswordBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    current_password: StrictStr = Field(max_length=PASSWORD_BODY_MAX)
    new_password: StrictStr = Field(max_length=PASSWORD_BODY_MAX)
    code: StrictStr | None = Field(default=None, max_length=CODE_MAX)


class TwoFactorBody(BaseModel):
    """The current password and a code: from the new secret to turn two-factor on, otherwise
    an authenticator or recovery code.
    """

    model_config = ConfigDict(extra="forbid")

    current_password: StrictStr = Field(max_length=PASSWORD_BODY_MAX)
    code: StrictStr = Field(max_length=CODE_MAX)


class TwoFactorState(Answer):
    enabled: bool
    pending: bool
    locked: bool
    recovery_codes_left: int


class TwoFactorSecret(Answer):
    """The secret waiting for its first code and its otpauth:// address, shown this once."""

    secret: str
    otpauth_uri: str


class RecoveryCodes(Answer):
    """New recovery codes, shown this once."""

    recovery_codes: list[str]
