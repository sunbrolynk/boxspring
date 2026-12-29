"""What the auth services refuse with; app.api.errors turns each into its HTTP answer."""

# Internal
from app.services.auth.scopes import Scope

BEARER_CHALLENGE = {"WWW-Authenticate": "Bearer"}
LOGIN_FAILED = "wrong username or password"
CODE_MISSING = "this account needs its two-factor code"
SESSION_ENDED = "your session ended; sign in again"


class AuthError(Exception):
    """No valid credential came with the request, or it ended while the request ran."""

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


class AccountChangedError(ForbiddenError):
    """The password or two-factor changed between the checks and the write they allowed."""

    def __init__(self) -> None:
        super().__init__("your account changed while this was being checked; try again")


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


class CodeRequiredError(AuthError):
    """The password was right and the account needs its two-factor code as well."""

    code = "CODE_REQUIRED"

    def __init__(self) -> None:
        super().__init__(CODE_MISSING)


class CodeRefusedError(AuthError):
    """The two-factor code given at sign-in was refused."""


class ChangeCodeError(ForbiddenError):
    """The two-factor code confirming a change was refused."""

    def __init__(self, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


class TwoFactorStateError(Exception):
    """Two-factor is not in the state this change needs, or the account changed under it."""
