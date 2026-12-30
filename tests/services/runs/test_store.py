# Standard library
import json
import logging
import sqlite3
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

# Third party
import pytest
from sqlalchemy import Engine

# Internal
from app.core.config import ConfigError, Settings
from app.core.logging import current_actor
from app.db.adopt import prepare_database
from app.services.runs import store
from app.services.runs.spec import RunKind, RunSpec
from tests.conftest import rows
from tests.galleries import add_gallery, statements
from tests.support import RUN_ROW, settings_for

SPLIT = 100


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return settings_for(tmp_path, LIBRARY_SPLIT=str(SPLIT))


@pytest.fixture
def engine(settings: Settings) -> Iterator[Engine]:
    engine = prepare_database(settings.database_path)
    yield engine
    engine.dispose()


def sql(settings: Settings, statement: str, *args: object) -> None:
    with closing(sqlite3.connect(settings.database_path)) as connection, connection:
        connection.execute(statement, args)


def started_run(engine: Engine, settings: Settings, ids: tuple[int, ...]) -> int:
    """A run a dead process left running: ids pending, then the first started, the second saved."""
    spec = RunSpec("download", ids=ids)
    run_id = store.create_run(engine, spec, settings, "api")
    store.begin_run(engine, run_id, spec, settings)
    store.add_items(engine, run_id, list(ids), False)
    store.set_item(engine, run_id, ids[0], "started")
    if len(ids) > 1:
        store.set_item(engine, run_id, ids[1], "saved")
    return run_id


def snapshot_files(folder: Path) -> dict[str, bytes | None]:
    return {
        str(path.relative_to(folder)): path.read_bytes() if path.is_file() else None
        for path in sorted(folder.rglob("*"))
    }


def test_recovery_marks_the_run_interrupted_and_removes_only_the_started_gallerys_temp(
    engine: Engine, settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    run_id = started_run(engine, settings, (300000, 300001, 300002))
    library = settings.library_path
    split = library / "300000~300099"
    split.mkdir(parents=True)
    (split / "300000.temp").write_bytes(b"half a zip")
    (split / "300001.temp").write_bytes(b"neighbour temp")
    (split / "300001 Done.cbz").write_bytes(b"finished cbz")
    (library / "300000").mkdir()
    (library / "300000" / "300000-00001.jpg").write_bytes(b"page")
    (library / "300000.temp").write_bytes(b"where split 0 would have put it")
    before = snapshot_files(library)

    assert store.recover_runs(engine) == [run_id]

    del before["300000~300099/300000.temp"]
    assert snapshot_files(library) == before
    items = rows(settings.database_path, "SELECT gallery_id, status FROM app_run_item")
    assert items == [(300000, "interrupted"), (300001, "saved"), (300002, "pending")]
    status = "SELECT status, saved, failed, error, finished_at IS NOT NULL FROM app_run"
    assert rows(settings.database_path, status) == [
        ("interrupted", 1, 0, "the app stopped during this run", 1)
    ]
    assert f"run marked interrupted run_id={run_id}" in caplog.text
    assert f"leftover temp removed run_id={run_id}" in caplog.text


def test_recovery_follows_the_runs_snapshot_not_todays_settings(
    engine: Engine, settings: Settings
) -> None:
    started_run(engine, replace(settings, library_split=0), (300000,))
    (settings.library_path / "300000~300099").mkdir(parents=True)
    (settings.library_path / "300000~300099" / "300000.temp").write_bytes(b"other layout")
    (settings.library_path / "300000.temp").write_bytes(b"the run's own temp")
    store.recover_runs(engine)
    assert not (settings.library_path / "300000.temp").exists()
    assert (settings.library_path / "300000~300099" / "300000.temp").exists()


def test_recovery_leaves_finished_and_queued_runs_alone(engine: Engine, settings: Settings) -> None:
    spec = RunSpec("download", ids=(300000,))
    queued = store.create_run(engine, spec, settings, "api")
    done = started_run(engine, settings, (300001,))
    store.finish_run(engine, done, "failed", Counter(), "x")
    assert store.recover_runs(engine) == []
    statuses = "SELECT id, status FROM app_run ORDER BY id"
    assert rows(settings.database_path, statuses) == [(queued, "queued"), (done, "failed")]


@pytest.mark.parametrize(
    "options",
    [
        "not json",
        json.dumps({"effective": "x"}),
        json.dumps({"effective": {"library_path": None, "library_split": 0}}),
        json.dumps({"effective": {"library_path": "LIB", "library_split": "../.."}}),
        json.dumps({"effective": {"library_path": "LIB", "library_split": -1}}),
    ],
    ids=["not-json", "not-an-object", "no-library", "split-as-path", "negative-split"],
)
def test_unusable_stored_options_remove_nothing_and_still_recover_the_run(
    engine: Engine, settings: Settings, caplog: pytest.LogCaptureFixture, options: str
) -> None:
    run_id = started_run(engine, settings, (300000,))
    library = settings.library_path
    sql(settings, "UPDATE app_run SET options_json = ?", options.replace("LIB", str(library)))
    library.mkdir()
    for name in ("300000.temp", "300000~300099"):
        (library / name).write_bytes(b"x")
    before = snapshot_files(settings.database_path.parent.parent)
    assert store.recover_runs(engine) == [run_id]
    current = snapshot_files(settings.database_path.parent.parent)
    assert {k: v for k, v in current.items() if not k.startswith("db/")} == {
        k: v for k, v in before.items() if not k.startswith("db/")
    }
    assert "leftover temp not removed" in caplog.text
    assert rows(settings.database_path, "SELECT status FROM app_run") == [("interrupted",)]


def test_a_library_path_crafted_to_climb_out_removes_no_folder_or_link(
    engine: Engine, settings: Settings, tmp_path: Path
) -> None:
    started_run(engine, settings, (300000,))
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = tmp_path / "victim.jpg"
    victim.write_bytes(b"keep")
    (outside / "300000~300099").mkdir()
    (outside / "300000~300099" / "300000.temp").mkdir()
    effective = {"library_path": f"{settings.library_path}/../outside", "library_split": SPLIT}
    sql(settings, "UPDATE app_run SET options_json = ?", json.dumps({"effective": effective}))
    store.recover_runs(engine)
    assert (outside / "300000~300099" / "300000.temp").is_dir()
    (outside / "300000~300099" / "300000.temp").rmdir()
    (outside / "300000~300099" / "300000.temp").symlink_to(victim)
    sql(settings, "UPDATE app_run SET status = 'running'")
    sql(settings, "UPDATE app_run_item SET status = 'started'")
    store.recover_runs(engine)
    assert (outside / "300000~300099" / "300000.temp").is_symlink()
    assert victim.read_bytes() == b"keep"


def test_a_gallery_id_crafted_as_a_path_cannot_redirect_the_temp_removal(
    engine: Engine, settings: Settings, tmp_path: Path
) -> None:
    started_run(engine, replace(settings, library_split=0), (300000,))
    sql(settings, "UPDATE app_run_item SET gallery_id = '../victim'")
    settings.library_path.mkdir()
    victim = tmp_path / "victim.temp"
    victim.write_bytes(b"not the app's")
    store.recover_runs(engine)
    assert victim.read_bytes() == b"not the app's"


def test_a_gallery_id_that_is_not_a_number_does_not_stop_recovery(
    engine: Engine, settings: Settings
) -> None:
    run_id = started_run(engine, settings, (300000,))
    sql(settings, "UPDATE app_run_item SET gallery_id = 'abc'")
    assert store.recover_runs(engine) == [run_id]


def days_ago(days: float) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds")


def add_run(settings: Settings, status: str, finished_days_ago: float | None) -> int:
    finished = None if finished_days_ago is None else days_ago(finished_days_ago)
    with closing(sqlite3.connect(settings.database_path)) as connection, connection:
        cursor = connection.execute(
            RUN_ROW, ("api", "download", status, "{}", "{}", days_ago(400), None, finished, None)
        )
        run_id = cursor.lastrowid
        connection.execute(
            "INSERT INTO app_run_item (run_id, gallery_id, position, status) "
            "VALUES (?, 1, 0, 'saved')",
            (run_id,),
        )
    assert run_id is not None
    return run_id


def kept_runs(settings: Settings) -> list[int]:
    return [i for (i,) in rows(settings.database_path, "SELECT id FROM app_run ORDER BY id")]


def kept_items(settings: Settings) -> list[int]:
    query = "SELECT DISTINCT run_id FROM app_run_item ORDER BY run_id"
    return [i for (i,) in rows(settings.database_path, query)]


@pytest.mark.parametrize(
    ("keep_days", "keep_runs", "kept"),
    [
        (90, 3, [3, 4, 5, 6, 7]),  # 3 is old but among the newest three finished
        (90, 0, [4, 5, 6, 7]),  # only age counts
        (0, 10, [1, 2, 3, 4, 5, 6, 7]),  # the count keeps everything
        (300, 0, [1, 2, 3, 4, 5, 6, 7]),  # the age keeps everything
        (0, 0, [5, 6]),  # queued and running are never pruned
    ],
)
def test_a_run_is_pruned_only_past_both_the_age_and_the_count(
    engine: Engine, settings: Settings, keep_days: int, keep_runs: int, kept: list[int]
) -> None:
    for status, age in [
        ("succeeded", 200),
        ("failed", 200),
        ("cancelled", 200),
        ("interrupted", 1),
        ("queued", 200),
        ("running", 200),
        ("succeeded", 2),
    ]:
        add_run(settings, status, age)
    deleted = store.prune(engine, keep_days, keep_runs, settings.log_path)
    assert kept_runs(settings) == kept
    assert kept_items(settings) == kept
    assert sorted(deleted) == sorted(set(range(1, 8)) - set(kept))


def test_a_pruned_run_loses_its_log_files_named_by_id_and_nothing_else(
    engine: Engine, settings: Settings, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    victim = tmp_path / "victim.log"
    victim.write_bytes(b"keep")
    old = add_run(settings, "succeeded", 200)
    kept = add_run(settings, "succeeded", 0)
    crafted = str(victim)
    sql(
        settings,
        "UPDATE app_run SET options_json = ?, source_json = ?, error = ?, kind = ? WHERE id = ?",
        json.dumps({"effective": {"library_path": crafted, "log_path": crafted}}),
        json.dumps({"id_file": crafted}),
        crafted,
        f"../../{victim.name}",
        old,
    )
    runs = settings.log_path / "runs"
    runs.mkdir(parents=True)
    for name in (f"{old}.log", f"{old}.log.1", f"{kept}.log", "server.log"):
        (runs / name).write_bytes(b"line\n")
    assert store.prune(engine, 90, 0, settings.log_path) == [old]
    assert sorted(p.name for p in runs.iterdir()) == [f"{kept}.log", "server.log"]
    assert victim.read_bytes() == b"keep"
    assert "run history pruned runs=1" in caplog.text


def test_a_log_name_held_by_a_folder_is_left_with_a_warning(
    engine: Engine, settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    old = add_run(settings, "succeeded", 200)
    (settings.log_path / "runs" / f"{old}.log").mkdir(parents=True)
    assert store.prune(engine, 90, 0, settings.log_path) == [old]
    assert (settings.log_path / "runs" / f"{old}.log").is_dir()
    assert f"run log not removed run_id={old}" in caplog.text
    assert kept_runs(settings) == []


def test_pruning_250k_items_takes_seconds_not_minutes(engine: Engine, settings: Settings) -> None:
    runs, per_run = 500, 500
    old = days_ago(200)
    with closing(sqlite3.connect(settings.database_path)) as connection, connection:
        connection.executemany(
            RUN_ROW,
            [("api", "download", "succeeded", "{}", "{}", old, None, old, None)] * runs,
        )
        connection.executemany(
            "INSERT INTO app_run_item (run_id, gallery_id, position, status) "
            "VALUES (?, ?, ?, 'saved')",
            ((run, gid, gid) for run in range(1, runs + 1) for gid in range(per_run)),
        )
    started = time.perf_counter()
    deleted = store.prune(engine, 90, 100, settings.log_path)
    elapsed = time.perf_counter() - started
    assert len(deleted) == runs - 100
    assert rows(settings.database_path, "SELECT count(*) FROM app_run_item") == [(100 * per_run,)]
    assert elapsed < 10, f"prune took {elapsed:.1f}s"


@pytest.mark.parametrize(
    "source",
    ['{"ids": []}', '{"tags": [""]}', '{"ids": [0]}', '{"tags": []}', '{"ids": "1"}', "{}"],
)
def test_a_stored_source_no_run_could_use_is_a_config_error(source: str) -> None:
    with pytest.raises(ConfigError, match="^stored run source"):
        store.spec_from_row("download", source, '{"overrides": {}}')
    spec = store.spec_from_row("download", '{"ids": [5]}', '{"overrides": {}}')
    assert spec.ids == (5,)


@pytest.mark.parametrize("found", [0, 2])
def test_recovery_logs_one_start_and_one_end_with_how_many_runs_it_found(
    engine: Engine,
    settings: Settings,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    found: int,
) -> None:
    caplog.set_level(logging.INFO)
    for gallery in range(found):
        started_run(engine, settings, (300000 + gallery,))
    actors: list[str | None] = []
    real = store._recover

    def watched(target: Engine) -> list[int]:
        actors.append(current_actor.get())
        return real(target)

    monkeypatch.setattr(store, "_recover", watched)
    assert len(store.recover_runs(engine)) == found
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("recovery ")]
    assert lines[0] == "recovery start" and len(lines) == 2
    assert lines[1].startswith("recovery end outcome=success duration_ms=")
    assert lines[1].endswith(f" found={found}")
    assert actors == ["recovery"] and current_actor.get() is None


def test_each_loop_outcome_word_is_counted_under_its_own_column() -> None:
    counts = Counter({"saved": 1, "skipped": 2, "not found": 3, "failed": 4, "other": 9})
    assert store.counted(counts) == {"saved": 1, "skipped": 2, "not_found": 3, "failed": 4}


def test_the_store_filters_the_run_list_by_status_and_kind(
    engine: Engine, settings: Settings
) -> None:
    for kind, status in (("metadata", "queued"), ("download", "failed"), ("download", "queued")):
        sql(
            settings,
            RUN_ROW,
            "api",
            kind,
            status,
            "{}",
            "{}",
            "2026-12-26T00:00:00+00:00",
            None,
            None,
            None,
        )

    def ids(statuses: list[str] | None = None, kind: RunKind | None = None) -> list[int]:
        page = store.list_runs(engine, 10, None, statuses, kind)
        assert page["next_before"] is None
        return [run["id"] for run in page["runs"]]

    assert ids() == [3, 2, 1]
    assert ids(statuses=["queued"]) == [3, 1]
    assert ids(statuses=["queued", "failed"], kind="download") == [3, 2]
    assert ids(statuses=[]) == []
    assert ids(kind="metadata") == [1]


@pytest.mark.parametrize("galleries", [1, 30])
def test_a_page_of_run_galleries_is_four_queries_however_many_it_holds(
    engine: Engine, settings: Settings, galleries: int
) -> None:
    for gallery_id in range(1, galleries + 1):
        add_gallery(settings.database_path, gallery_id, tags=[("artist", "a")])
    ids = list(range(1, galleries + 2))
    run_id = store.create_run(engine, RunSpec("download", ids=tuple(ids)), settings, "api")
    store.add_items(engine, run_id, ids, False)
    with statements(engine) as seen:
        answer = store.list_items(engine, run_id, None, 200, None)
    assert answer is not None
    assert [item["gallery"] is None for item in answer["items"]] == [False] * galleries + [True]
    assert answer["items"][0]["gallery"]["artists"] == ["a"]
    assert len(seen) == 4


def test_run_galleries_of_an_unknown_run_are_none(engine: Engine) -> None:
    assert store.list_items(engine, 9, None, 50, None) is None
