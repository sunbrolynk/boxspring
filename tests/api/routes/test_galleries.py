# Standard library
import base64
from typing import Any

# Third party
import pytest

# Internal
from app.services.auth.scopes import Scope
from tests.api.routes.test_tokens import bearer
from tests.galleries import add_gallery
from tests.support import Server

READ_ROUTES = ("/api/galleries", "/api/galleries/7", "/api/tags", "/api/runs/1/galleries")


def get(server: Server, path: str, **params: Any) -> Any:
    response = server.http.get(path, params=params)
    assert response.status_code == 200, response.text
    return response.json()


def ids(answer: Any) -> list[int]:
    return [item["id"] for item in answer["items"]]


@pytest.mark.parametrize("path", READ_ROUTES)
def test_a_read_token_reads_and_signed_out_is_a_401(browser: Server, path: str) -> None:
    add_gallery(browser.settings.database_path, 7)
    browser.add_run("queued")
    assert browser.http.get(path).status_code == 401
    assert browser.http.get(path, headers=bearer(browser.engine, Scope.READ)).status_code == 200


def test_the_default_listing_is_50_newest_ids_first_with_a_cursor_on(server: Server) -> None:
    for gallery_id in range(1, 52):
        add_gallery(server.settings.database_path, gallery_id)
    first = get(server, "/api/galleries")
    assert ids(first) == list(range(51, 1, -1))
    assert ids(get(server, "/api/galleries", cursor=first["next_cursor"])) == [1]
    assert len(get(server, "/api/galleries", limit=200)["items"]) == 51


def test_filters_sort_and_order_reach_the_listing(server: Server) -> None:
    database = server.settings.database_path
    add_gallery(database, 1, english="Alpha", pages=5, tags=[("tag", "x"), ("language", "en")])
    add_gallery(database, 2, english="Beta", pages=9, tags=[("tag", "x"), ("artist", "y")])
    add_gallery(database, 3, english="alphabet", pages=1, tags=[("tag", "x"), ("artist", "y")])
    listing = "/api/galleries"
    assert ids(get(server, listing, q="ALPHA")) == [3, 1]
    assert ids(get(server, listing, tag=["tag:x", "artist:y"])) == [3, 2]
    assert ids(get(server, listing, language="en")) == [1]
    assert ids(get(server, listing, sort="pages")) == [2, 1, 3]
    assert ids(get(server, listing, sort="pages", order="asc")) == [3, 1, 2]
    paged = get(server, listing, sort="pages", order="asc", limit=1)
    resumed = get(server, listing, sort="pages", order="asc", cursor=paged["next_cursor"])
    assert ids(resumed) == [1, 2]


@pytest.mark.parametrize(
    ("params", "field"),
    [
        ({"limit": 0}, "limit"),
        ({"limit": 201}, "limit"),
        ({"q": ""}, "q"),
        ({"tag": "x"}, "tag"),
        ({"tag": "artist"}, "tag"),
        ({"tag": "artist:"}, "tag"),
        ({"tag": "author:x"}, "tag"),
        ({"tag": "Artist:x"}, "tag"),
        ({"tag": ["tag:x"] * 21}, "tag"),
        ({"language": ""}, "language"),
        ({"sort": "added"}, "sort"),
        ({"order": "up"}, "order"),
        ({"cursor": "a+b"}, "cursor"),
        ({"cursor": "a" * 2049}, "cursor"),
    ],
)
def test_a_bad_listing_value_is_a_422_naming_it(
    server: Server, params: dict[str, Any], field: str
) -> None:
    response = server.http.get("/api/galleries", params=params)
    assert response.status_code == 422
    problems = response.json()["detail"]
    assert {tuple(problem["loc"][:2]) for problem in problems} == {("query", field)}


def test_twenty_tags_are_taken(server: Server) -> None:
    add_gallery(server.settings.database_path, 1, tags=[("tag", "x")])
    assert ids(get(server, "/api/galleries", tag=["tag:x"] * 20)) == [1]


def test_a_tampered_cursor_is_a_422_with_a_code(server: Server) -> None:
    for gallery_id in (1, 2):
        add_gallery(server.settings.database_path, gallery_id)
    cursor = get(server, "/api/galleries", limit=1)["next_cursor"]
    for tampered in (cursor[:-2], "AAAA"):
        response = server.http.get("/api/galleries", params={"cursor": tampered})
        assert response.status_code == 422
        assert response.json()["code"] == "INVALID_CURSOR"
    other_sort = server.http.get("/api/galleries", params={"cursor": cursor, "sort": "pages"})
    assert other_sort.status_code == 422
    assert other_sort.json() == {
        "detail": "the cursor is malformed, or for another sort or order",
        "code": "INVALID_CURSOR",
    }


def test_a_gallery_reads_in_full_and_an_unknown_one_is_a_404_with_a_code(server: Server) -> None:
    add_gallery(server.settings.database_path, 7, upload_date="2020-02-02 05:30:21")
    detail = get(server, "/api/galleries/7")
    assert (detail["id"], detail["upload_date"]) == (7, "2020-02-02T05:30:21+00:00")
    missing = server.http.get("/api/galleries/8")
    assert missing.status_code == 404
    assert missing.json() == {
        "detail": "gallery 8 is not in the database",
        "code": "GALLERY_NOT_FOUND",
    }
    assert server.http.get("/api/galleries/0").status_code == 422
    assert server.http.get(f"/api/galleries/{2**63}").status_code == 422
    assert server.http.get(f"/api/galleries/{2**63 - 1}").status_code == 404


def test_title_is_a_sort(server: Server) -> None:
    database = server.settings.database_path
    add_gallery(database, 1, english="b")
    add_gallery(database, 2, english=None)
    add_gallery(database, 3, english="A")
    assert ids(get(server, "/api/galleries", sort="title", order="asc")) == [3, 1, 2]
    paged = get(server, "/api/galleries", sort="title", limit=1)
    assert ids(get(server, "/api/galleries", sort="title", cursor=paged["next_cursor"])) == [3, 2]


def test_a_1024_character_title_pages_on_through_the_route(server: Server) -> None:
    database = server.settings.database_path
    for gallery_id in (1, 2, 3):
        add_gallery(database, gallery_id, pretty="題名" * 512 + str(gallery_id))
    seen: list[int] = []
    cursor = None
    for _ in range(4):
        page = get(
            server,
            "/api/galleries",
            sort="title",
            limit=1,
            **({"cursor": cursor} if cursor else {}),
        )
        seen += ids(page)
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen == [3, 2, 1]


@pytest.mark.parametrize(
    "body", [b'["\\ud800","desc",2]', b'["id","\\udfff",2]', b'["id","desc","\\ud800"]']
)
def test_a_cursor_holding_a_lone_surrogate_is_a_422_with_a_code(
    server: Server, body: bytes
) -> None:
    add_gallery(server.settings.database_path, 2)
    cursor = base64.urlsafe_b64encode(body).decode().rstrip("=")
    response = server.http.get("/api/galleries", params={"cursor": cursor})
    assert response.status_code == 422
    assert response.json()["code"] == "INVALID_CURSOR"
