# Third party
import pytest

# Internal
from app.services.auth import scopes
from app.services.auth.scopes import Scope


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
