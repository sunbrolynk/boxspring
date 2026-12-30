# Standard library
from collections.abc import Iterator

# Third party
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute, iter_route_contexts

# Internal
from app.api.deps import Require
from app.api.middleware import ASSETS, PUBLIC
from app.services.auth.scopes import Scope
from tests.support import Server

ASSET_ROUTE = "/assets/{name:path}"
READ, RUN, ADMIN = (Scope.READ, False), (Scope.RUN, False), (Scope.ADMIN, False)
SESSION, SESSION_ADMIN = (Scope.READ, True), (Scope.ADMIN, True)
# Every route the app has and the one rule guarding it; None is public. A route added without
# an entry here, or with a different rule, fails.
EXPECTED: dict[tuple[str, str], tuple[Scope, bool] | None] = {
    ("GET", "/api/health"): None,
    ("POST", "/api/setup"): None,
    ("POST", "/api/session"): None,
    ("GET", "/api/system"): READ,
    ("GET", "/api/openapi.json"): READ,
    ("GET", "/api/settings"): READ,
    ("GET", "/api/settings/nhentai-api-key"): READ,
    ("GET", "/api/runs"): READ,
    ("GET", "/api/runs/{run_id}"): READ,
    ("GET", "/api/runs/{run_id}/log"): READ,
    ("GET", "/api/runs/{run_id}/galleries"): READ,
    ("GET", "/api/galleries"): READ,
    ("GET", "/api/galleries/{gallery_id}"): READ,
    ("GET", "/api/tags"): READ,
    ("GET", "/api/logs"): READ,
    ("GET", "/api/logs/file"): READ,
    ("GET", "/api/logs/download"): READ,
    ("GET", "/api/galleries/{gallery_id}/cover"): READ,
    ("GET", "/api/storage"): READ,
    ("DELETE", "/api/logs/file"): SESSION_ADMIN,
    ("GET", "/api/session"): READ,
    ("POST", "/api/runs"): RUN,
    ("POST", "/api/runs/{run_id}/cancel"): RUN,
    ("PATCH", "/api/settings"): ADMIN,
    ("PUT", "/api/settings/nhentai-api-key"): ADMIN,
    ("DELETE", "/api/settings/nhentai-api-key"): ADMIN,
    ("DELETE", "/api/session"): SESSION,
    ("GET", "/api/sessions"): SESSION,
    ("DELETE", "/api/sessions"): SESSION,
    ("DELETE", "/api/sessions/{session_id}"): SESSION,
    ("PUT", "/api/account/password"): SESSION,
    ("GET", "/api/account/totp"): SESSION,
    ("POST", "/api/account/totp"): SESSION,
    ("POST", "/api/account/totp/confirm"): SESSION,
    ("POST", "/api/account/totp/disable"): SESSION,
    ("POST", "/api/account/recovery-codes"): SESSION,
    ("GET", "/api/tokens"): SESSION_ADMIN,
    ("POST", "/api/tokens"): SESSION_ADMIN,
    ("DELETE", "/api/tokens/{token_id}"): SESSION_ADMIN,
    ("GET", "/api/setup"): None,
    ("GET", "/login"): None,
    ("GET", "/setup"): None,
    ("GET", "/favicon.ico"): None,
    ("GET", ASSET_ROUTE): None,
    ("GET", "/{path:page}"): READ,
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
    # The assets route is public by its path prefix, which tests/api/test_pages.py proves.
    public = {key for key, rule in EXPECTED.items() if rule is None} - {("GET", ASSET_ROUTE)}
    assert set(PUBLIC) == public
    assert ASSET_ROUTE.startswith(ASSETS)
