# Third party
import pytest

# Internal
from tests.support import Server

SECURITY = {
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
    "cache-control": "no-store",
}
# One request per write route; each is harmless when it gets through.
WRITES = [
    ("POST", "/api/v1/runs/999/cancel", None),
    ("PUT", "/api/v1/settings/nhentai-api-key", {"key": [1]}),
    ("PATCH", "/api/v1/settings", {"LIBRARY_SPLIT": 7}),
    ("DELETE", "/api/v1/settings/nhentai-api-key", None),
]
PASSED = {"POST": 404, "PUT": 422, "PATCH": 200, "DELETE": 200}


def security(response: object) -> dict[str, str | None]:
    headers = response.headers  # type: ignore[attr-defined]
    return {k: headers.get(k) for k in SECURITY}


@pytest.mark.parametrize(("method", "path", "body"), [("GET", "/api/v1/system", None), *WRITES])
def test_a_host_that_is_not_this_computer_is_refused_with_400(
    server: Server, method: str, path: str, body: object
) -> None:
    response = server.http.request(method, path, json=body, headers={"host": "evil.example"})
    assert response.status_code == 400
    assert security(response) == SECURITY
    # The PATCH sends 7, not the default 0: still 0 means it never took effect.
    assert server.runtime.settings.current.library_split == 0


@pytest.mark.parametrize(
    "host", ["127.0.0.1", "127.0.0.1:8000", "localhost", "localhost:51234", "[::1]", "[::1]:9000"]
)
def test_this_computers_names_pass_on_any_port(server: Server, host: str) -> None:
    assert server.http.get("/api/v1/system", headers={"host": host}).status_code == 200
    patched = server.http.patch(
        "/api/v1/settings", json={"LIBRARY_SPLIT": 0}, headers={"host": host}
    )
    assert patched.status_code == 200


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
@pytest.mark.parametrize(
    ("headers", "allowed"),
    [
        ({"sec-fetch-site": "cross-site"}, False),
        ({"sec-fetch-site": "same-site"}, False),
        ({"sec-fetch-site": "same-origin"}, True),
        ({"sec-fetch-site": "none"}, True),
        # Sec-Fetch-Site decides when present, even over a matching Origin.
        ({"sec-fetch-site": "cross-site", "origin": "http://127.0.0.1"}, False),
        ({"origin": "http://evil.example"}, False),
        ({"origin": "null"}, False),
        ({"origin": "https://127.0.0.1"}, False),
        ({"origin": "http://127.0.0.1:8000"}, False),
        ({"origin": "http://127.0.0.1"}, True),
        ({}, True),
    ],
)
def test_a_write_from_another_site_is_refused_with_403(
    server: Server, method: str, headers: dict[str, str], allowed: bool
) -> None:
    [(_, path, body)] = [w for w in WRITES if w[0] == method]
    response = server.http.request(method, path, json=body, headers=headers)
    if allowed:
        assert response.status_code == PASSED[method]
    else:
        assert response.status_code == 403
        assert response.headers["content-type"] == "application/json"
        assert response.json() == {"detail": "cross-site request refused"}
        assert security(response) == SECURITY


def test_a_write_is_refused_before_it_takes_effect(server: Server) -> None:
    response = server.http.patch(
        "/api/v1/settings", json={"LIBRARY_SPLIT": 5}, headers={"origin": "http://evil.example"}
    )
    assert response.status_code == 403
    assert server.runtime.settings.current.library_split == 0


def test_a_read_from_another_site_passes(server: Server) -> None:
    for headers in ({"origin": "http://evil.example"}, {"sec-fetch-site": "cross-site"}):
        assert server.http.get("/api/v1/system", headers=headers).status_code == 200


def test_the_origin_matches_the_host_with_its_port(server: Server) -> None:
    response = server.http.patch(
        "/api/v1/settings",
        json={"LIBRARY_SPLIT": 0},
        headers={"host": "localhost:8123", "origin": "http://localhost:8123"},
    )
    assert response.status_code == 200
    other = server.http.patch(
        "/api/v1/settings",
        json={"LIBRARY_SPLIT": 0},
        headers={"host": "localhost:8123", "origin": "http://localhost:8124"},
    )
    assert other.status_code == 403
