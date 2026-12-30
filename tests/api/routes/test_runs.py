# Standard library
import json
import sqlite3
from contextlib import closing
from typing import Any

# Third party
import pytest

# Internal
from app.services.runs.spec import MAX_RUN_IDS
from app.services.runtime import MAX_QUEUED_RUNS
from tests.support import RUN_ROW, Server


def post(server: Server, body: object) -> Any:
    return server.http.post("/api/runs", json=body)


def test_a_run_is_queued_with_its_source_and_effective_options(server: Server) -> None:
    response = post(
        server, {"kind": "download", "ids": [300000, 500000], "overrides": {"library_split": 100}}
    )
    assert response.status_code == 201
    run = response.json()
    assert (run["id"], run["kind"], run["trigger"], run["status"]) == (
        1,
        "download",
        "api",
        "queued",
    )
    assert run["source"] == {"ids": [300000, 500000]}
    assert run["options"]["library_split"] == 100
    assert run["options"]["library_path"] == str(server.root / "library")
    assert "nhentai_api_key" not in run["options"]
    stored = json.loads(server.sql("SELECT options_json FROM app_run")[0][0])
    assert stored["overrides"] == {"library_split": 100}
    tags = post(server, {"kind": "metadata", "tags": ["tag:a", "pages:<4"]})
    assert tags.status_code == 201 and tags.json()["source"] == {"tags": ["tag:a", "pages:<4"]}


@pytest.mark.parametrize(
    "body",
    [
        {"kind": "download", "ids": ["1"]},
        {"kind": "download", "ids": [True]},
        {"kind": "download", "ids": [1.0]},
        {"kind": "download", "ids": [0]},
        {"kind": "download", "ids": [-3]},
        {"kind": "download", "ids": [2147483648]},
        {"kind": "download", "ids": []},
        {"kind": "download", "tags": []},
        {"kind": "download", "tags": [""]},
        {"kind": "download", "tags": [1]},
        {"kind": "download"},
        {"kind": "download", "ids": [1], "tags": ["a"]},
        {"kind": "delete", "ids": [1]},
        {"kind": "download", "ids": [1], "id_file": "/etc/passwd"},
        {"kind": "download", "ids": [1], "overrides": {"library_path": "/tmp/x"}},
        {"kind": "download", "ids": [1], "overrides": {"follow_folder_symlinks": False}},
        {"kind": "download", "ids": [1], "overrides": {"download_workers": 0}},
        {"kind": "download", "ids": [1], "overrides": {"download_workers": "4"}},
        {"kind": "download", "ids": [1], "overrides": []},
    ],
)
def test_a_bad_run_request_is_a_422_and_queues_nothing(server: Server, body: object) -> None:
    response = post(server, body)
    assert response.status_code == 422
    assert server.sql("SELECT count(*) FROM app_run") == [(0,)]
    assert post(server, {"kind": "download", "ids": [1]}).status_code == 201


def test_more_ids_than_a_run_takes_is_a_413(server: Server) -> None:
    response = post(server, {"kind": "download", "ids": [1] * (MAX_RUN_IDS + 1)})
    assert response.status_code == 413
    assert server.sql("SELECT count(*) FROM app_run") == [(0,)]
    assert post(server, {"kind": "download", "ids": [1] * MAX_RUN_IDS}).status_code == 201


def test_the_queue_holds_at_most_1000_waiting_runs(server: Server) -> None:
    with closing(sqlite3.connect(server.settings.database_path)) as connection, connection:
        connection.executemany(
            RUN_ROW,
            [("api", "download", "queued", "{}", '{"ids": [1]}', "t", None, None, None)]
            * (MAX_QUEUED_RUNS - 1),
        )
    assert post(server, {"kind": "download", "ids": [1]}).status_code == 201
    full = post(server, {"kind": "download", "ids": [1]})
    assert full.status_code == 409
    assert full.json() == {"detail": f"{MAX_QUEUED_RUNS} runs are already queued"}
    server.sql("UPDATE app_run SET status = 'cancelled' WHERE id = 1")
    assert post(server, {"kind": "download", "ids": [1]}).status_code == 201


def test_runs_list_newest_first_and_page_back_with_before(server: Server) -> None:
    for _ in range(5):
        post(server, {"kind": "metadata", "ids": [1]})

    def ids(query: str) -> list[int]:
        return [run["id"] for run in server.http.get(f"/api/runs{query}").json()["runs"]]

    assert ids("") == [5, 4, 3, 2, 1]
    assert ids("?limit=2") == [5, 4]
    assert ids("?limit=2&before=4") == [3, 2]
    assert ids("?before=1") == []
    for query in ("?limit=0", "?limit=201", "?before=0", "?limit=x"):
        assert server.http.get(f"/api/runs{query}").status_code == 422


def test_next_before_pages_on_while_runs_remain_and_is_null_on_a_last_page_that_is_full(
    server: Server,
) -> None:
    for _ in range(4):
        post(server, {"kind": "metadata", "ids": [1]})

    def page(query: str) -> tuple[list[int], int | None]:
        body = server.http.get(f"/api/runs{query}").json()
        return [run["id"] for run in body["runs"]], body["next_before"]

    assert page("?limit=2") == ([4, 3], 3)
    assert page("?limit=2&before=3") == ([2, 1], None)
    assert page("?limit=3&before=3") == ([2, 1], None)
    assert page("?limit=4") == ([4, 3, 2, 1], None)
    assert page("?limit=3") == ([4, 3, 2], 2)
    assert page("?before=1") == ([], None)


def test_the_run_list_keeps_only_the_statuses_and_kind_asked_for(server: Server) -> None:
    queued = server.add_run("queued", kind="metadata")
    failed = server.add_run("failed", kind="download")
    cancelled = server.add_run("cancelled", kind="metadata")
    interrupted = server.add_run("interrupted", kind="download")

    def ids(query: str) -> list[int]:
        response = server.http.get(f"/api/runs{query}")
        assert response.status_code == 200
        return [run["id"] for run in response.json()["runs"]]

    assert ids("") == [interrupted, cancelled, failed, queued]
    assert ids("?status=failed") == [failed]
    assert ids("?status=queued,cancelled") == [cancelled, queued]
    assert ids("?status=running") == []
    assert ids("?kind=download") == [interrupted, failed]
    assert ids("?kind=metadata&status=failed,cancelled") == [cancelled]
    body = server.http.get("/api/runs?status=queued,failed,interrupted&limit=1").json()
    assert body["next_before"] == interrupted
    rest = server.http.get(f"/api/runs?status=queued,failed,interrupted&before={interrupted}")
    assert [run["id"] for run in rest.json()["runs"]] == [failed, queued]


@pytest.mark.parametrize(
    "query",
    [
        "status=done",
        "status=",
        "status=queued,",
        "status=,queued",
        "status=queued,,failed",
        "status=QUEUED",
        "status=queued%20",
        "status=queued;failed",
        "kind=scan",
        "kind=",
    ],
)
def test_a_status_or_kind_the_runs_do_not_have_is_a_422_listing_the_problem(
    server: Server, query: str
) -> None:
    response = server.http.get(f"/api/runs?{query}")
    assert response.status_code == 422
    [problem] = response.json()["detail"]
    assert set(problem) == {"loc", "msg", "type"}
    assert problem["loc"] == ["query", query.split("=")[0]]


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/runs/9"),
        ("POST", "/api/runs/9/cancel"),
        ("GET", "/api/runs/9/log"),
        ("GET", "/api/runs/9/galleries"),
    ],
)
def test_an_unknown_run_is_a_404_and_a_bad_id_a_422(server: Server, method: str, path: str) -> None:
    response = server.http.request(method, path)
    assert response.status_code == 404
    assert response.json() == {"detail": "run 9 not found", "code": "RUN_NOT_FOUND"}
    assert server.http.request(method, path.replace("/9", "/0")).status_code == 422


def test_cancelling_a_queued_run_cancels_it_at_once(server: Server) -> None:
    run_id = post(server, {"kind": "download", "ids": [1]}).json()["id"]
    response = server.http.post(f"/api/runs/{run_id}/cancel")
    assert response.status_code == 200
    assert response.json()["status"] == "cancelled"
    assert response.json()["error"] == "cancelled before it started"
    again = server.http.post(f"/api/runs/{run_id}/cancel")
    assert again.status_code == 409
    assert again.json() == {"detail": f"run {run_id} is cancelled"}
    assert server.runtime.worker.run_next() is False


@pytest.mark.parametrize("status", ["succeeded", "failed", "interrupted", "running"])
def test_cancelling_a_run_that_is_not_waiting_or_being_run_is_a_409(
    server: Server, status: str
) -> None:
    run_id = server.add_run(status)
    response = server.http.post(f"/api/runs/{run_id}/cancel")
    assert response.status_code == 409
    assert server.sql(f"SELECT status FROM app_run WHERE id = {run_id}") == [(status,)]


def write_log(server: Server, run_id: int, rotated: bytes, current: bytes) -> None:
    folder = server.settings.log_path / "runs"
    folder.mkdir(parents=True, exist_ok=True)
    if rotated:
        (folder / f"{run_id}.log.1").write_bytes(rotated)
    (folder / f"{run_id}.log").write_bytes(current)


def test_the_log_reads_the_rotated_file_then_the_current_one_from_an_offset(
    server: Server,
) -> None:
    run_id = server.add_run("succeeded")
    rotated, current = "first ☃\n".encode(), b"second\nthird\n"
    write_log(server, run_id, rotated, current)
    whole = server.http.get(f"/api/runs/{run_id}/log")
    assert whole.status_code == 200
    assert whole.headers["content-type"] == "text/plain; charset=utf-8"
    assert whole.content == rotated + current
    assert whole.headers["x-log-offset"] == str(len(rotated + current))
    middle = server.http.get(f"/api/runs/{run_id}/log?offset={len(rotated) - 2}")
    assert middle.content == rotated[-2:] + current
    tail = server.http.get(f"/api/runs/{run_id}/log?offset={len(rotated) + 7}")
    assert tail.content == b"third\n"
    end = len(rotated + current)
    done = server.http.get(f"/api/runs/{run_id}/log?offset={end}")
    assert (done.content, done.headers["x-log-offset"]) == (b"", str(end))
    (server.settings.log_path / "runs" / f"{run_id}.log").write_bytes(current + b"fourth\n")
    more = server.http.get(f"/api/runs/{run_id}/log?offset={end}")
    assert (more.content, more.headers["x-log-offset"]) == (b"fourth\n", str(end + 7))
    assert server.http.get(f"/api/runs/{run_id}/log?offset=-1").status_code == 422


def test_a_run_whose_log_is_missing_or_pruned_answers_404(server: Server) -> None:
    run_id = server.add_run("succeeded")
    missing = server.http.get(f"/api/runs/{run_id}/log")
    assert missing.status_code == 404
    assert missing.json() == {"detail": f"run {run_id} has no log", "code": "RUN_LOG_NOT_FOUND"}
    write_log(server, 77, b"", b"orphan file\n")
    assert server.http.get("/api/runs/77/log").status_code == 404


def test_a_log_over_1_mib_is_read_in_1_mib_pieces_through_the_route(server: Server) -> None:
    run_id = server.add_run("succeeded")
    cap = 1024 * 1024
    body = b"".join(b"line %07d\n" % n for n in range(100_000))
    assert cap < len(body) < 2 * cap
    write_log(server, run_id, b"", body)
    first = server.http.get(f"/api/runs/{run_id}/log")
    assert len(first.content) == cap and first.headers["x-log-offset"] == str(cap)
    rest = server.http.get(f"/api/runs/{run_id}/log?offset={cap}")
    assert first.content + rest.content == body
    assert rest.headers["x-log-offset"] == str(len(body))


def add_items(server: Server, run_id: int, statuses: list[str]) -> None:
    for n, status in enumerate(statuses):
        server.sql(
            "INSERT INTO app_run_item (run_id, gallery_id, position, status) VALUES (?, ?, ?, ?)",
            run_id,
            n + 1,
            n,
            status,
        )


COUNTS = ("saved", "skipped", "not_found", "failed")


def counts(run: dict[str, Any]) -> tuple[int, ...]:
    return tuple(run[key] for key in COUNTS)


def test_a_running_run_shows_its_progress_from_its_galleries(server: Server) -> None:
    run_id = server.add_run("running")
    add_items(
        server,
        run_id,
        ["saved", "saved", "skipped", "not_found", "failed", "started", "pending", "pending"],
    )
    one = server.http.get(f"/api/runs/{run_id}").json()
    [listed] = server.http.get("/api/runs").json()["runs"]
    assert counts(one) == counts(listed) == (2, 1, 1, 1)


def test_a_finished_run_shows_its_stored_counts(server: Server) -> None:
    run_id = server.add_run("succeeded")
    server.sql(
        "UPDATE app_run SET saved = 7, skipped = 6, not_found = 5, failed = 4 WHERE id = ?", run_id
    )
    add_items(server, run_id, ["saved"])
    assert counts(server.http.get(f"/api/runs/{run_id}").json()) == (7, 6, 5, 4)
    assert counts(server.http.get("/api/runs").json()["runs"][0]) == (7, 6, 5, 4)


def test_a_null_override_is_refused_naming_it(server: Server) -> None:
    body = {"kind": "download", "ids": [1], "overrides": {"download_workers": None}}
    response = server.http.post("/api/runs", json=body)
    assert response.status_code == 422
    assert "DOWNLOAD_WORKERS" in response.json()["detail"]
    assert server.sql("SELECT count(*) FROM app_run") == [(0,)]


BIG = 2**63


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", f"/api/runs/{BIG}"),
        ("GET", f"/api/runs?before={BIG}"),
        ("POST", f"/api/runs/{BIG}/cancel"),
        ("GET", f"/api/runs/{BIG}/log"),
        ("GET", f"/api/runs/{BIG}/galleries"),
        ("GET", f"/api/runs/1/galleries?after_position={BIG}"),
    ],
)
def test_a_run_id_past_sqlites_largest_integer_is_a_422(
    server: Server, method: str, path: str
) -> None:
    assert server.http.request(method, path).status_code == 422
    largest = path.replace(str(BIG), str(BIG - 1))
    assert server.http.request(method, largest).status_code in (200, 404)
