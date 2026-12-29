"""What a credential may do: read < run < admin."""

# Standard library
import enum


class Scope(enum.IntEnum):
    READ = 1
    RUN = 2
    ADMIN = 3

    @classmethod
    def parse(cls, text: object) -> "Scope | None":
        """The scope a stored or sent word names; None for anything else, which denies."""
        return next((scope for scope in cls if scope.name.lower() == text), None)

    @classmethod
    def from_word(cls, text: object) -> "Scope":
        """The scope a sent word names; ValueError, never repeating the word, for any other."""
        scope = cls.parse(text)
        if scope is None:
            raise ValueError(f"a scope is one of {', '.join(SCOPE_WORDS)}")
        return scope

    @property
    def word(self) -> str:
        return self.name.lower()


SCOPE_WORDS = tuple(scope.word for scope in Scope)


ROLE_SCOPES = {"admin": Scope.ADMIN}


def role_scope(role: object) -> Scope | None:
    """The widest scope a role allows; None for a role this build does not know."""
    return ROLE_SCOPES.get(role) if isinstance(role, str) else None
