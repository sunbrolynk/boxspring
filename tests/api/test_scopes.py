# Standard library
from collections.abc import Iterator

# Third party
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute, iter_route_contexts

# Internal
from app.api.deps import Require
from app.api.middleware import PUBLIC
from app.services.auth.scopes import Scope
from tests.support import Server

READ, RUN, ADMIN = (Scope.READ, False), (Scope.RUN, False), (Scope.ADMIN, False)
SESSION, SESSION_ADMIN = (Scope.READ, True), (Scope.ADMIN, True)
# Every route the app has and the one rule guarding it; None is public. A route added without
# an entry here, or with a different rule, fails.
EXPECTED: dict[tuple[str, str], tuple[Scope, bool] | None] = {
    ("GET", "/api/v1/health"): None,
    ("POST", "/api/v1/setup"): None,
    ("POST", "/api/v1/session"): None,
    ("GET", "/api/v1/system"): READ,
    ("GET", "/api/v1/openapi.json"): READ,
    ("GET", "/api/v1/settings"): READ,
    ("GET", "/api/v1/settings/nhentai-api-key"): READ,
    ("GET", "/api/v1/runs"): READ,
    ("GET", "/api/v1/runs/{run_id}"): READ,
    ("GET", "/api/v1/runs/{run_id}/log"): READ,
    ("GET", "/api/v1/session"): READ,
    ("POST", "/api/v1/runs"): RUN,
    ("POST", "/api/v1/runs/{run_id}/cancel"): RUN,
    ("PATCH", "/api/v1/settings"): ADMIN,
    ("PUT", "/api/v1/settings/nhentai-api-key"): ADMIN,
    ("DELETE", "/api/v1/settings/nhentai-api-key"): ADMIN,
    ("DELETE", "/api/v1/session"): SESSION,
    ("GET", "/api/v1/sessions"): SESSION,
    ("DELETE", "/api/v1/sessions"): SESSION,
    ("DELETE", "/api/v1/sessions/{session_id}"): SESSION,
    ("PUT", "/api/v1/account/password"): SESSION,
    ("GET", "/api/v1/tokens"): SESSION_ADMIN,
    ("POST", "/api/v1/tokens"): SESSION_ADMIN,
    ("DELETE", "/api/v1/tokens/{token_id}"): SESSION_ADMIN,
}


def requires(dependant: Dependant) -> Iterator[Require]:
    for dependency in dependant.dependencies:
        if isinstance(dependency.call, Require):
            yield dependency.call
        yield from requires(dependency)


def test_every_route_has_exactly_the_access_rule_in_the_table(server: Server) -> None:
    found: dict[tuple[str, str], tuple[Scope, bool] | None] = {}
    # Included routers are resolved to the routes they serve, with prefixes and router-level
    # dependencies applied, the same way the OpenAPI schema sees them.
    for route in iter_route_contexts(server.app.routes):
        assert type(route.original_route) is APIRoute, (
            f"{route.original_route!r} is not an API route"
        )
        rules = list(requires(route.dependant))
        assert len(rules) <= 1, f"{route.path} has {len(rules)} access rules"
        rule = (rules[0].scope, rules[0].session_only) if rules else None
        assert route.path is not None
        for method in route.methods or ():
            assert (method, route.path) not in found, f"{method} {route.path} twice"
            found[(method, route.path)] = rule
    assert found == EXPECTED


def test_the_gate_lets_through_exactly_the_public_routes_unauthenticated() -> None:
    assert set(PUBLIC) == {key for key, rule in EXPECTED.items() if rule is None}
