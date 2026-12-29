# Third party
import pytest

# Internal
from app.services.auth import scopes
from app.services.auth.scopes import SCOPE_WORDS, Scope


def test_scopes_order_read_below_run_below_admin() -> None:
    assert Scope.READ < Scope.RUN < Scope.ADMIN
    assert [scope.word for scope in Scope] == ["read", "run", "admin"]


@pytest.mark.parametrize(
    ("text", "scope"),
    [
        ("read", Scope.READ),
        ("run", Scope.RUN),
        ("admin", Scope.ADMIN),
        ("ADMIN", None),
        (" admin", None),
        ("superuser", None),
        ("", None),
        (3, None),
        (None, None),
    ],
)
def test_only_an_exact_scope_word_parses_and_anything_else_denies(
    text: object, scope: Scope | None
) -> None:
    assert Scope.parse(text) is scope


@pytest.mark.parametrize(
    ("role", "scope"),
    [("admin", Scope.ADMIN), ("Admin", None), ("root", None), ("", None), (None, None), (1, None)],
)
def test_a_role_this_build_does_not_know_allows_nothing(role: object, scope: Scope | None) -> None:
    assert scopes.role_scope(role) is scope


@pytest.mark.parametrize("word", SCOPE_WORDS)
def test_from_word_gives_the_scope_a_known_word_names(word: str) -> None:
    assert Scope.from_word(word).word == word


@pytest.mark.parametrize("word", ["owner-9f2c", "ADMIN", "", None, 3])
def test_from_word_refuses_any_other_word_without_repeating_it(word: object) -> None:
    with pytest.raises(ValueError, match="a scope is one of read, run, admin") as caught:
        Scope.from_word(word)
    if isinstance(word, str) and word:
        assert word not in str(caught.value)


def test_the_scope_words_run_from_narrowest_to_widest() -> None:
    assert SCOPE_WORDS == ("read", "run", "admin")
