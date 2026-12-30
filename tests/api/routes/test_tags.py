# Standard library
from typing import Any

# Third party
import pytest

# Internal
from tests.api.routes.test_galleries import get
from tests.galleries import add_gallery
from tests.support import Server


def test_tags_are_listed_with_counts_by_type_and_name(server: Server) -> None:
    database = server.settings.database_path
    add_gallery(database, 1, tags=[("artist", "maru"), ("tag", "maru")])
    add_gallery(database, 2, tags=[("artist", "maru")])
    assert get(server, "/api/tags")["items"] == [
        {"type": "artist", "name": "maru", "galleries": 2},
        {"type": "tag", "name": "maru", "galleries": 1},
    ]
    assert get(server, "/api/tags", type="tag", q="MAR")["items"] == [
        {"type": "tag", "name": "maru", "galleries": 1}
    ]
    assert len(get(server, "/api/tags", limit=1)["items"]) == 1


@pytest.mark.parametrize(
    ("params", "field"),
    [
        ({"type": "author"}, "type"),
        ({"q": ""}, "q"),
        ({"limit": 0}, "limit"),
        ({"limit": 201}, "limit"),
    ],
)
def test_a_bad_tag_query_value_is_a_422_naming_it(
    server: Server, params: dict[str, Any], field: str
) -> None:
    response = server.http.get("/api/tags", params=params)
    assert response.status_code == 422
    [problem] = response.json()["detail"]
    assert problem["loc"] == ["query", field]


def test_tags_come_50_at_a_time_unless_asked(server: Server) -> None:
    add_gallery(server.settings.database_path, 1, tags=[("tag", f"t{n}") for n in range(201)])
    assert len(get(server, "/api/tags")["items"]) == 50
    assert len(get(server, "/api/tags", limit=200)["items"]) == 200
