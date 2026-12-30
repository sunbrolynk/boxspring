"""The built web interface, from the folder create_app was given: its files, and index.html
for every page its client-side router draws. Until it is built, each answers a plain 404.

The gate decides who sees what: the sign-in and setup pages, the favicon and the assets are
public, every other page needs a credential.
"""

# Standard library
from pathlib import Path

# Third party
from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, PlainTextResponse, Response

# Internal
from app.api.deps import ReadCaller
from app.api.middleware import ASSETS, FAVICON, LOGIN_PAGE, SETUP_PAGE
from app.api.routes.pages.schemas import PAGE_PATH
from app.core.files import file_inside

CONTENT_SECURITY_POLICY = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
)
# Every name under assets/ carries a hash of its content, so a changed file is a new name.
IMMUTABLE = "public, max-age=31536000, immutable"
REVALIDATE = "no-cache"
NOT_BUILT = "The web interface is not built. The API answers under /api/.\n"
NOT_FOUND = "Not found.\n"
# Fixed rather than from mimetypes, which reads the Windows registry: one mapping .js to
# text/plain makes the browser refuse every script under nosniff.
MEDIA_TYPES = {
    ".html": "text/html",
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".css": "text/css",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".woff2": "font/woff2",
    ".ico": "image/vnd.microsoft.icon",
    ".json": "application/json",
    ".map": "application/json",
    ".webp": "image/webp",
    ".avif": "image/avif",
}
UNKNOWN_MEDIA_TYPE = "application/octet-stream"


router = APIRouter(include_in_schema=False)


def _send(found: Path | None, cache: str, missing: str) -> Response:
    headers = {"content-security-policy": CONTENT_SECURITY_POLICY}
    if found is None:
        return PlainTextResponse(missing, status_code=404, headers=headers)
    media_type = MEDIA_TYPES.get(found.suffix.lower(), UNKNOWN_MEDIA_TYPE)
    return FileResponse(found, media_type=media_type, headers={**headers, "cache-control": cache})


def _root(request: Request) -> Path:
    root: Path = request.app.state.web_root
    return root


def shell(request: Request) -> Response:
    return _send(file_inside(_root(request), "index.html"), REVALIDATE, NOT_BUILT)


for public_page in (LOGIN_PAGE, SETUP_PAGE):
    router.add_api_route(public_page, shell, methods=["GET"])


@router.get(FAVICON)
def favicon(request: Request) -> Response:
    return _send(file_inside(_root(request), FAVICON.lstrip("/")), REVALIDATE, NOT_FOUND)


@router.get(ASSETS + "{name:path}")
def asset(request: Request, name: str) -> Response:
    # Checked against the whole folder, so a linked assets folder cannot lead outside it.
    return _send(file_inside(_root(request), ASSETS.lstrip("/") + name), IMMUTABLE, NOT_FOUND)


@router.get(PAGE_PATH)
def page_shell(request: Request, _caller: ReadCaller) -> Response:
    return shell(request)
