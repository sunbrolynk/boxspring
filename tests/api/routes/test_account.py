# Third party
import httpx
import pytest

# Internal
from tests.support import OWNER_PASSWORD, Server, cookie, log_in, session_of

NEW_PASSWORD = "a brand new passphrase for this 9d"
WHOAMI = "/api/v1/session"


def change(server: Server, secret: str, current: str, new: str = NEW_PASSWORD) -> httpx.Response:
    body = {"current_password": current, "new_password": new}
    response: httpx.Response = server.http.put(
        "/api/v1/account/password", headers=cookie(secret), json=body
    )
    return response


def test_a_password_change_ends_every_session_and_hands_back_one_that_works(
    browser: Server,
) -> None:
    secret, other = session_of(log_in(browser.http)), session_of(log_in(browser.http))
    response = change(browser, secret, OWNER_PASSWORD)
    assert response.status_code == 204
    fresh = session_of(response)
    assert fresh not in (secret, other)
    for ended in (secret, other):
        assert browser.http.get(WHOAMI, headers=cookie(ended)).status_code == 401
    assert browser.http.get(WHOAMI, headers=cookie(fresh)).status_code == 200
    token = {"Authorization": f"Bearer {browser.token}"}
    assert browser.http.get(WHOAMI, headers=token).status_code == 200
    assert log_in(browser.http).status_code == 401
    assert log_in(browser.http, NEW_PASSWORD).status_code == 204


def test_the_returned_cookie_keeps_the_remember_me_choice(browser: Server) -> None:
    secret = session_of(log_in(browser.http, remember=True))
    response = change(browser, secret, OWNER_PASSWORD)
    assert "Max-Age=2592000" in response.headers["set-cookie"]


@pytest.mark.parametrize(
    ("current", "new", "status"),
    [
        ("not my password", NEW_PASSWORD, 403),
        (OWNER_PASSWORD, "tiny pw", 422),
        (OWNER_PASSWORD, "owner owner owner", 422),
    ],
)
def test_a_refused_change_leaves_the_password_and_sessions_alone(
    browser: Server, current: str, new: str, status: int
) -> None:
    secret = session_of(log_in(browser.http))
    response = change(browser, secret, current, new)
    assert response.status_code == status
    assert new not in response.text and current not in response.text
    assert browser.http.get(WHOAMI, headers=cookie(secret)).status_code == 200
    assert log_in(browser.http).status_code == 204


def test_an_api_token_cannot_change_the_password(browser: Server) -> None:
    body = {"current_password": OWNER_PASSWORD, "new_password": NEW_PASSWORD}
    token = {"Authorization": f"Bearer {browser.token}"}
    response = browser.http.put("/api/v1/account/password", headers=token, json=body)
    assert response.status_code == 403
    assert log_in(browser.http).status_code == 204
