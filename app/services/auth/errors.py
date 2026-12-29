"""What the auth services refuse with; app.api.errors turns each into its HTTP answer."""

# Internal
from app.services.auth.scopes import Scope

BEARER_CHALLENGE = {"WWW-Authenticate": "Bearer"}
LOGIN_FAILED = "wrong username or password"


class AuthError(Exception):
    """No valid credential came with the request."""

    headers = BEARER_CHALLENGE


class LoginFailedError(AuthError):
    """The same answer for an unknown username and a wrong password."""

    def __init__(self) -> None:
        super().__init__(LOGIN_FAILED)


class ForbiddenError(Exception):
    """The credential is valid but may not do this."""


class ScopeTooWideError(ForbiddenError):
    """A token asked for more than its owner's role allows."""

    def __init__(self, scope: Scope) -> None:
        super().__init__(f"a token cannot have more than the {scope.word} scope")


class CurrentPasswordError(ForbiddenError):
    """The current password given to confirm a change is wrong."""

    def __init__(self) -> None:
        super().__init__("the current password is wrong")


class ThrottledError(Exception):
    """Too many failed attempts; retry after the given seconds."""

    def __init__(self, retry_after: int) -> None:
        super().__init__(f"too many failed attempts; try again in {retry_after} seconds")
        self.retry_after = retry_after
        self.headers = {"Retry-After": str(retry_after)}


class BusyError(Exception):
    """No password hashing slot came free in time."""


class RuleError(ValueError):
    """A username, token name or expiry breaks a rule; the message never repeats the value."""


class PasswordRuleError(RuleError):
    """A new password breaks a rule; the message names the rule, never the password."""


class AccountExistsError(Exception):
    """The one account already exists."""


class NoAccountError(Exception):
    """No account exists yet."""


class SetupClosedError(Exception):
    """There is no setup code to claim: an account exists, or the claim already happened."""


class SetupCodeError(ForbiddenError):
    """The setup code given is wrong."""
