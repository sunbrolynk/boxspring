# Third party
import httpx
import pytest

# Internal
from app.api.schemas import PASSWORD_BODY_MAX
from app.services.auth import passwords
from tests.support import OWNER, OWNER_PASSWORD, Server, cookie, log_in, session_of

# The API's documented cap, written out so a change to the constant shows up here.
BODY_MAX = 1024


def send(server: Server, field: str, password: str) -> httpx.Response:
    """A request carrying password in field, every other field right."""
    if field == "session.password":
        body = {"username": OWNER, "password": password}
        response: httpx.Response = server.http.post("/api/session", json=body)
        return response
    session = cookie(session_of(log_in(server.http)))
    if field == "tokens.current_password":
        body = {"name": "s", "scope": "admin", "current_password": password}
        response = server.http.post("/api/tokens", headers=session, json=body)
    elif field == "totp.current_password":
        body = {"current_password": password, "code": "000000"}
        response = server.http.post("/api/account/totp/confirm", headers=session, json=body)
    else:
        body = {"current_password": OWNER_PASSWORD, "new_password": "a brand new passphrase 5e"}
        body[field.removeprefix("account.")] = password
        response = server.http.put("/api/account/password", headers=session, json=body)
    return response


# What the service answers a password of exactly BODY_MAX characters with.
SERVICE_ANSWERS = {
    "session.password": 401,
    "account.current_password": 403,
    "account.new_password": 422,
    "totp.current_password": 403,
    "tokens.current_password": 403,
}


@pytest.mark.parametrize("field", list(SERVICE_ANSWERS))
def test_a_password_at_the_body_cap_reaches_the_service_and_one_past_it_does_not(
    browser: Server, field: str
) -> None:
    longest = send(browser, field, "p" * BODY_MAX)
    assert longest.status_code == SERVICE_ANSWERS[field]
    # The service's answers carry a sentence; only the schema's carries a list of errors.
    assert isinstance(longest.json()["detail"], str)
    past = send(browser, field, "p" * (BODY_MAX + 1))
    assert past.status_code == 422
    assert [e["type"] for e in past.json()["detail"]] == ["string_too_long"]


def test_the_body_cap_leaves_room_for_the_password_rules_own_refusal() -> None:
    assert PASSWORD_BODY_MAX > passwords.MAX_LENGTH
