# Standard library
from typing import Any

# Third party
import pytest
from sqlalchemy import event

# Internal
from app.services.runs import store
from tests.galleries import add_gallery
from tests.support import Server


def run_with(server: Server, ids: list[int]) -> int:
    run_id = server.add_run("running")
    store.add_items(server.engine, run_id, ids, False)
    return run_id


def page(server: Server, run_id: int, query: str = "") -> Any:
    response = server.http.get(f"/api/runs/{run_id}/galleries{query}")
    assert response.status_code == 200, response.text
    return response.json()


def positions(answer: Any) -> list[int]:
    return [item["position"] for item in answer["items"]]


def test_each_gallery_shows_its_outcome_and_its_stored_summary_or_null(server: Server) -> None:
    add_gallery(server.settings.database_path, 300000, english="Stored", tags=[("artist", "maru")])
    run_id = run_with(server, [300000, 500000])
    store.set_item(server.engine, run_id, 300000, "saved")
    store.set_item(server.engine, run_id, 500000, "failed", "HTTP 503")
    first, second = page(server, run_id)["items"]
    assert first["gallery_id"] == 300000 and first["status"] == "saved"
    assert first["error"] is None and first["finished_at"] is not None
    assert first["gallery"]["title_english"] == "Stored"
    assert first["gallery"]["artists"] == ["maru"]
    assert second == {
        "gallery_id": 500000,
        "position": 1,
        "status": "failed",
        "error": "HTTP 503",
        "finished_at": second["finished_at"],
        "gallery": None,
    }


def test_an_empty_run_is_an_empty_last_page(server: Server) -> None:
    assert page(server, server.add_run("queued")) == {"items": [], "next_after": None}


def test_pages_follow_run_order_and_an_exactly_full_page_is_the_last(server: Server) -> None:
    run_id = run_with(server, [5, 3, 9, 1])
    assert positions(page(server, run_id, "?limit=4")) == [0, 1, 2, 3]
    assert page(server, run_id, "?limit=4")["next_after"] is None
    first = page(server, run_id, "?limit=3")
    assert ([item["gallery_id"] for item in first["items"]], first["next_after"]) == ([5, 3, 9], 2)
    last = page(server, run_id, "?limit=3&after_position=2")
    assert (positions(last), last["next_after"]) == ([3], None)
    assert page(server, run_id, "?after_position=3") == {"items": [], "next_after": None}


def test_status_keeps_the_galleries_in_any_of_the_given_states(server: Server) -> None:
    run_id = run_with(server, [1, 2, 3, 4])
    store.set_item(server.engine, run_id, 2, "saved")
    store.set_item(server.engine, run_id, 3, "not_found")
    store.set_item(server.engine, run_id, 4, "saved")
    assert positions(page(server, run_id, "?status=saved")) == [1, 3]
    assert positions(page(server, run_id, "?status=saved,not_found")) == [1, 2, 3]
    assert positions(page(server, run_id, "?status=pending")) == [0]
    filtered = page(server, run_id, "?status=saved&limit=1")
    assert (positions(filtered), filtered["next_after"]) == ([1], 1)
    assert positions(page(server, run_id, "?status=saved&after_position=1")) == [3]


@pytest.mark.parametrize(
    "query",
    [
        "status=done",
        "status=saved,",
        "status=not found",
        "status=queued",
        "limit=0",
        "limit=201",
        "after_position=-1",
        "after_position=x",
    ],
)
def test_a_bad_query_value_is_a_422_naming_it(server: Server, query: str) -> None:
    run_id = run_with(server, [1])
    response = server.http.get(f"/api/runs/{run_id}/galleries?{query}")
    assert response.status_code == 422
    [problem] = response.json()["detail"]
    assert problem["loc"] == ["query", query.split("=")[0]]


def test_the_largest_page_is_200(server: Server) -> None:
    run_id = run_with(server, list(range(1, 202)))
    answer = page(server, run_id, "?limit=200")
    assert (len(answer["items"]), answer["next_after"]) == (200, 199)
    assert len(page(server, run_id)["items"]) == 50


@pytest.mark.parametrize("galleries", [1, 30])
def test_a_page_is_the_same_few_queries_however_many_galleries_it_holds(
    server: Server, galleries: int
) -> None:
    for gallery_id in range(1, galleries + 1):
        add_gallery(server.settings.database_path, gallery_id, tags=[("artist", "a")])
    run_id = run_with(server, list(range(1, galleries + 2)))
    seen: list[str] = []

    def record(*args: Any) -> None:
        if args[2] != "BEGIN":
            seen.append(args[2])

    event.listen(server.engine, "before_cursor_execute", record)
    try:
        answer = store.list_items(server.engine, run_id, None, 200, None)
    finally:
        event.remove(server.engine, "before_cursor_execute", record)
    assert answer is not None
    assert [item["gallery"] is None for item in answer["items"]] == [False] * galleries + [True]
    assert len(seen) == 4
