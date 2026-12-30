# Standard library
import errno
import logging
import os
from collections.abc import Iterator
from pathlib import Path

# Third party
import pytest
from starlette import responses

# Internal
from tests.conftest import FakeClock
from tests.support import Server, TestClient, restored_logging, serve

SHELL = b"<!doctype html><title>shell</title><script type=module src=/assets/app.abc123.js>"
SCRIPT = b"console.log(1)\n"
ICON = b"\x00\x00\x01\x00"
LEAKED = b"outside the web folder"
NOT_BUILT = "The web interface is not built. The API answers under /api/.\n"
CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
)
IMMUTABLE = "public, max-age=31536000, immutable"


def build(server: Server) -> Path:
    """A built web interface under server.root/web, and a file beside it no route may serve."""
    web = server.root / "web"
    (web / "assets" / "sub").mkdir(parents=True)
    (web / "index.html").write_bytes(SHELL)
    (web / "assets" / "app.abc123.js").write_bytes(SCRIPT)
    (web / "favicon.ico").write_bytes(ICON)
    (server.root / "secret.txt").write_bytes(LEAKED)
    return web


@pytest.fixture
def built(browser: Server) -> Server:
    build(browser)
    return browser


@pytest.fixture
def fresh(tmp_path: Path, clock: FakeClock, caplog: pytest.LogCaptureFixture) -> Iterator[Server]:
    """No account yet, so setup is still to do."""
    caplog.set_level(logging.INFO)
    with restored_logging(), serve(tmp_path, clock, auth=False) as running:
        yield running


def link_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == "app.core.files" and r.levelno == logging.WARNING
    ]


def registry_maps_everything_to_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """What FileResponse guesses when a Windows registry maps .js and the rest to text/plain."""
    monkeypatch.setattr(responses, "guess_type", lambda *_args, **_kwargs: ("text/plain", None))


def as_token(server: Server) -> dict[str, str]:
    return {"Authorization": f"Bearer {server.token}"}


def assert_shell(response: object) -> None:
    assert response.status_code == 200  # type: ignore[attr-defined]
    assert response.content == SHELL  # type: ignore[attr-defined]
    headers = response.headers  # type: ignore[attr-defined]
    assert headers["content-type"].startswith("text/html")
    assert headers.get_list("cache-control") == ["no-cache"]
    assert headers["content-security-policy"] == CSP
    assert (headers["x-content-type-options"], headers["referrer-policy"]) == (
        "nosniff",
        "no-referrer",
    )


@pytest.mark.parametrize("path", ["/", "/runs/5", "/login", "/setup", "/assets/app.abc123.js"])
def test_before_a_build_every_page_is_a_plain_404_and_the_api_still_answers(
    browser: Server, path: str
) -> None:
    signed_in = browser.http.get(path, headers=as_token(browser))
    assert signed_in.status_code == 404
    assert signed_in.headers["content-type"].startswith("text/plain")
    assert signed_in.headers["content-security-policy"] == CSP
    if not path.startswith("/assets/"):
        assert signed_in.text == NOT_BUILT
    assert browser.http.get("/api/health").status_code == 200


def test_before_a_build_a_signed_out_page_lands_on_the_not_built_page_once(
    browser: Server,
) -> None:
    response = browser.http.get("/runs/5")
    assert [r.headers["location"] for r in response.history] == ["/login"]
    assert (response.status_code, response.text) == (404, NOT_BUILT)


@pytest.mark.parametrize("path", ["/", "/runs/5"])
def test_a_signed_out_page_is_sent_to_login_once_and_login_is_the_shell(
    built: Server, path: str
) -> None:
    response = built.http.get(path)
    assert [r.status_code for r in response.history] == [302]
    assert response.history[0].headers["location"] == "/login"
    assert response.url.path == "/login"
    assert_shell(response)


@pytest.mark.parametrize("path", ["/login", "/setup"])
def test_the_sign_in_and_setup_pages_are_the_shell_without_a_credential(
    built: Server, path: str
) -> None:
    response = built.http.get(path, follow_redirects=False)
    assert_shell(response)


def test_before_any_account_a_page_is_sent_to_setup_once_and_setup_is_the_shell(
    fresh: Server,
) -> None:
    build(fresh)
    response = fresh.http.get("/runs/5")
    assert [r.headers["location"] for r in response.history] == ["/setup"]
    assert_shell(response)


@pytest.mark.parametrize("path", ["/", "/runs/5", "/index.html", "/apix", "/settings/api"])
def test_a_signed_in_page_is_the_shell(built: Server, path: str) -> None:
    assert_shell(built.http.get(path, headers=as_token(built), follow_redirects=False))


def test_a_top_level_page_opened_from_another_site_is_the_shell(built: Server) -> None:
    headers = {**as_token(built), "sec-fetch-site": "cross-site", "origin": "http://evil.example"}
    assert_shell(built.http.get("/runs/5", headers=headers, follow_redirects=False))
    refused = built.http.post("/runs/5", headers=headers, follow_redirects=False)
    assert refused.status_code == 403


def test_a_page_for_a_host_this_server_does_not_answer_to_is_refused(built: Server) -> None:
    for path in ("/login", "/assets/app.abc123.js"):
        assert built.http.get(path, headers={"host": "evil.example"}).status_code == 400


def test_an_asset_is_public_and_cached_for_good(built: Server) -> None:
    response = built.http.get("/assets/app.abc123.js", follow_redirects=False)
    assert (response.status_code, response.content) == (200, SCRIPT)
    assert "javascript" in response.headers["content-type"]
    assert response.headers.get_list("cache-control") == [IMMUTABLE]
    assert response.headers["content-security-policy"] == CSP


@pytest.mark.parametrize(
    ("name", "content_type"),
    [
        ("app.abc123.js", "text/javascript; charset=utf-8"),
        ("chunk.abc123.MJS", "text/javascript; charset=utf-8"),
        ("app.abc123.css", "text/css; charset=utf-8"),
        ("logo.abc123.svg", "image/svg+xml"),
        ("logo.abc123.png", "image/png"),
        ("photo.abc123.webp", "image/webp"),
        ("manifest.abc123.json", "application/json"),
        ("font.abc123.woff2", "font/woff2"),
        ("app.abc123.js.map", "application/json"),
        ("photo.abc123.avif", "image/avif"),
        ("notes.abc123.txt", "application/octet-stream"),
        ("no-extension", "application/octet-stream"),
    ],
)
def test_an_asset_type_comes_from_a_fixed_map_never_the_system_registry(
    built: Server, monkeypatch: pytest.MonkeyPatch, name: str, content_type: str
) -> None:
    registry_maps_everything_to_text(monkeypatch)
    (built.root / "web" / "assets" / name).write_bytes(SCRIPT)
    response = built.http.get(f"/assets/{name}")
    assert response.status_code == 200
    assert response.headers["content-type"] == content_type


def test_the_shell_and_favicon_types_come_from_the_fixed_map(
    built: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry_maps_everything_to_text(monkeypatch)
    assert built.http.get("/login").headers["content-type"] == "text/html; charset=utf-8"
    favicon = built.http.get("/favicon.ico").headers["content-type"]
    assert favicon == "image/vnd.microsoft.icon"


def test_the_favicon_is_public_and_revalidated(built: Server) -> None:
    response = built.http.get("/favicon.ico", follow_redirects=False)
    assert (response.status_code, response.content) == (200, ICON)
    assert response.headers.get_list("cache-control") == ["no-cache"]


@pytest.mark.parametrize(
    "path",
    [
        "/assets/missing.js",
        "/assets/",
        "/assets/sub",
        "/assets/..%2F..%2Fsecret.txt",
        "/assets/%2E%2E%2F%2E%2E%2Fsecret.txt",
        "/assets/a%00b.js",
        "/assets/" + "a" * 5000,
    ],
)
def test_an_asset_that_is_not_a_file_in_the_folder_is_a_404(
    built: Server, caplog: pytest.LogCaptureFixture, path: str
) -> None:
    response = built.http.get(path, follow_redirects=False)
    assert response.status_code == 404
    assert response.text == "Not found.\n"
    assert response.headers.get_list("cache-control") == ["no-store"]
    # A name the client made up spends no warning a real link out of the folder would need.
    assert link_warnings(caplog) == []


def test_a_link_inside_the_folder_is_served_and_one_leading_out_is_not(
    built: Server, caplog: pytest.LogCaptureFixture
) -> None:
    web = built.root / "web"
    (web / "assets" / "alias.js").symlink_to(web / "assets" / "app.abc123.js")
    (web / "assets" / "leak.js").symlink_to(built.root / "secret.txt")
    assert built.http.get("/assets/alias.js").content == SCRIPT
    assert link_warnings(caplog) == []
    leaked = built.http.get("/assets/leak.js")
    assert leaked.status_code == 404 and LEAKED not in leaked.content
    [warning] = link_warnings(caplog)
    assert "leak.js is a link leading out of" in warning


def test_an_index_leading_out_of_the_folder_is_refused_with_a_warning(
    built: Server, caplog: pytest.LogCaptureFixture
) -> None:
    index = built.root / "web" / "index.html"
    index.unlink()
    index.symlink_to(built.root / "secret.txt")
    response = built.http.get("/login")
    assert response.status_code == 404 and LEAKED not in response.content
    [warning] = link_warnings(caplog)
    assert "index.html is a link leading out of" in warning


def test_an_index_in_a_link_loop_is_refused_with_a_warning(
    built: Server, caplog: pytest.LogCaptureFixture
) -> None:
    index = built.root / "web" / "index.html"
    index.unlink()
    index.symlink_to(index)
    assert built.http.get("/login").status_code == 404
    [warning] = link_warnings(caplog)
    assert "index.html goes through a link loop" in warning


@pytest.mark.parametrize(
    ("code", "status"), [(errno.ENAMETOOLONG, 404), (errno.EINVAL, 404), (errno.EIO, 500)]
)
def test_only_a_name_that_cannot_be_a_file_counts_as_absent(
    built: Server,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    code: int,
    status: int,
) -> None:
    def failing(_path: Path) -> bool:
        raise OSError(code, os.strerror(code))

    http = TestClient(built.app, base_url="http://127.0.0.1", raise_server_exceptions=False)
    monkeypatch.setattr(Path, "is_file", failing)
    response = http.get("/assets/app.abc123.js")
    assert response.status_code == status
    failures = [r for r in caplog.records if "could not look for a file to serve" in r.getMessage()]
    assert len(failures) == (status == 500)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a folder whatever its mode")
@pytest.mark.parametrize("path", ["/login", "/assets/app.abc123.js"])
def test_an_unreadable_web_folder_is_a_logged_500_never_not_built(
    built: Server, caplog: pytest.LogCaptureFixture, path: str
) -> None:
    web = built.root / "web"
    # Its own client, so the 500 is answered instead of raised into the test.
    http = TestClient(built.app, base_url="http://127.0.0.1", raise_server_exceptions=False)
    web.chmod(0)
    try:
        response = http.get(path, follow_redirects=False)
    finally:
        web.chmod(0o755)
    assert response.status_code == 500
    assert response.text != NOT_BUILT and str(web) not in response.text
    [line] = [r for r in caplog.records if r.name == "app.core.files"]
    assert line.levelno == logging.ERROR
    assert "could not look for a file to serve" in line.getMessage()
    assert "PermissionError" in line.getMessage()


def test_a_linked_assets_folder_leading_out_serves_nothing(built: Server) -> None:
    web, outside = built.root / "web", built.root / "outside"
    outside.mkdir()
    (outside / "x.js").write_bytes(LEAKED)
    (web / "assets" / "app.abc123.js").unlink()
    (web / "assets" / "sub").rmdir()
    (web / "assets").rmdir()
    (web / "assets").symlink_to(outside)
    leaked = built.http.get("/assets/x.js")
    assert leaked.status_code == 404 and LEAKED not in leaked.content


@pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
@pytest.mark.parametrize("path", ["/api/x", "/api/runs/1/nope", "/api"])
def test_an_unknown_api_path_is_a_json_404_never_the_shell(
    built: Server, method: str, path: str
) -> None:
    response = built.http.request(method, path, headers=as_token(built))
    assert response.status_code == 404
    assert response.json() == {"detail": "Not Found"}
    assert response.headers.get_list("cache-control") == ["no-store"]


def test_a_signed_out_api_request_is_still_401_json_with_a_build(built: Server) -> None:
    response = built.http.get("/api/runs", follow_redirects=False)
    assert response.status_code == 401
    assert response.json()["code"] == "UNAUTHENTICATED"
    assert response.headers.get_list("cache-control") == ["no-store"]


def test_api_answers_keep_no_store_and_carry_no_page_policy(built: Server) -> None:
    for response in (
        built.http.get("/api/health"),
        built.http.get("/api/system", headers=as_token(built)),
    ):
        assert response.status_code == 200
        assert response.headers.get_list("cache-control") == ["no-store"]
        assert "content-security-policy" not in response.headers


def test_setup_is_not_needed_once_an_account_exists(browser: Server) -> None:
    response = browser.http.get("/api/setup")
    assert (response.status_code, response.json()) == (200, {"needed": False})
    assert response.headers.get_list("cache-control") == ["no-store"]


def test_setup_is_needed_before_any_account_exists(fresh: Server) -> None:
    response = fresh.http.get("/api/setup")
    assert (response.status_code, response.json()) == (200, {"needed": True})
