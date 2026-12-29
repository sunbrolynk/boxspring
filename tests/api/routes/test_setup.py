# Standard library
from collections.abc import Iterator
from pathlib import Path

# Third party
import httpx
import pytest

# Internal
from app.services.auth.setup import setup_path
from tests.conftest import FakeClock
from tests.support import OWNER_PASSWORD, Server, cookie, restored_logging, serve, session_of

WHOAMI = "/api/session"


@pytest.fixture
def fresh(tmp_path: Path, clock: FakeClock, cheap_scrypt: None) -> Iterator[Server]:
    """A server with no account yet, as on first start."""
    with restored_logging(), serve(tmp_path, clock, auth=False) as running:
        yield running


def code_of(server: Server) -> str:
    return setup_path(server.settings.database_path).read_text(encoding="ascii").strip()


def claim(server: Server, code: str, username: str = "me") -> httpx.Response:
    body = {"code": code, "username": username, "password": OWNER_PASSWORD}
    response: httpx.Response = server.http.post("/api/setup", json=body)
    server.http.cookies.clear()
    return response


def test_the_right_code_creates_the_account_signs_in_and_works_only_once(fresh: Server) -> None:
    code = code_of(fresh)
    response = claim(fresh, code)
    assert response.status_code == 204
    secret = session_of(response)
    assert "samesite=strict" in response.headers["set-cookie"].lower()
    assert fresh.http.get(WHOAMI, headers=cookie(secret)).json()["username"] == "me"
    assert not setup_path(fresh.settings.database_path).exists()
    again = claim(fresh, code, "intruder")
    assert again.status_code == 404
    assert fresh.sql("SELECT username FROM app_user") == [("me",)]


def test_a_wrong_code_is_403_and_the_right_one_still_works(fresh: Server) -> None:
    code = code_of(fresh)
    wrong = claim(fresh, "A" * 20)
    assert wrong.status_code == 403
    assert wrong.json() == {"detail": "wrong setup code"}
    assert fresh.sql("SELECT count(*) FROM app_user") == [(0,)]
    assert claim(fresh, code).status_code == 204


def test_a_rule_breaking_password_does_not_use_up_the_code(fresh: Server) -> None:
    code = code_of(fresh)
    body = {"code": code, "username": "me", "password": "short"}
    assert fresh.http.post("/api/setup", json=body).status_code == 422
    assert claim(fresh, code).status_code == 204


def test_wrong_codes_are_throttled_per_address(fresh: Server) -> None:
    code = code_of(fresh)
    for _ in range(10):
        assert claim(fresh, "B" * 20).status_code == 403
    throttled = claim(fresh, code)
    assert throttled.status_code == 429
    assert throttled.headers["retry-after"] == "60"
    fresh.clock.now += 60
    assert claim(fresh, code).status_code == 204


def test_with_an_account_there_is_no_code_file_and_setup_is_404(
    tmp_path: Path, clock: FakeClock
) -> None:
    with restored_logging(), serve(tmp_path, clock) as server:
        assert not setup_path(server.settings.database_path).exists()
        response = server.http.post(
            "/api/setup", json={"code": "A" * 20, "username": "x", "password": "y" * 20}
        )
        assert response.status_code == 404


def test_a_1024_character_setup_password_meets_the_rule_and_1025_the_schema(
    fresh: Server,
) -> None:
    code = code_of(fresh)
    for length, kind in ((1024, str), (1025, list)):
        body = {"code": code, "username": "me", "password": "p" * length}
        response = fresh.http.post("/api/setup", json=body)
        assert response.status_code == 422
        assert isinstance(response.json()["detail"], kind)
    assert claim(fresh, code).status_code == 204
