"""Time the gallery queries on a generated library: 20,000 galleries and 200,000 tag links.

    python -m tests.services.galleries.measure [--index]

Writes a scratch database in a temporary folder and removes it after; nothing is kept.
--index adds an index on Hentai_Tag(tag_id) first, to see what one would change.
"""

# Standard library
import argparse
import random
import sqlite3
import statistics
import tempfile
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

# Internal
from app.db.adopt import prepare_database
from app.services.galleries import catalog
from app.services.runs import store
from tests.galleries import HENTAI_ROW

GALLERIES = 20_000
LINKS_EACH = 10
TYPES = {"tag": 3000, "artist": 1500, "group": 400, "parody": 300, "character": 600}
LANGUAGES = ("english", "japanese", "chinese", "translated")
REPEATS = 7


def fill(database: Path) -> None:
    rng = random.Random(1)
    tags = [(kind, f"{kind} {n}") for kind, count in TYPES.items() for n in range(count)]
    tags += [("language", name) for name in LANGUAGES]
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.executemany(
            "INSERT INTO Tag (id, name, type, url) VALUES (?, ?, ?, '')",
            [(n + 1, name, kind) for n, (kind, name) in enumerate(tags)],
        )
        language_ids = range(len(tags) - len(LANGUAGES) + 1, len(tags) + 1)
        for gallery_id in range(1, GALLERIES + 1):
            date = (
                f"20{rng.randint(14, 26)}-0{rng.randint(1, 9)}-1{rng.randint(0, 9)}T00:00:00+00:00"
            )
            connection.execute(
                HENTAI_ROW,
                (
                    gallery_id,
                    1,
                    0,
                    rng.randint(1, 300),
                    None,
                    f"Title {gallery_id} Shoujo",
                    f"題名 {gallery_id}",
                    f"Pretty {gallery_id}",
                    date,
                ),
            )
            chosen = {rng.choice(language_ids)}
            while len(chosen) < LINKS_EACH:
                chosen.add(rng.randint(1, len(tags) - len(LANGUAGES)))
            connection.executemany(
                "INSERT INTO Hentai_Tag (hentai_id, tag_id) VALUES (?, ?)",
                [(gallery_id, tag_id) for tag_id in chosen],
            )


def timed(name: str, call: Callable[[], Any]) -> None:
    times = []
    for _ in range(REPEATS):
        start = time.perf_counter()
        call()
        times.append((time.perf_counter() - start) * 1000)
    print(f"{name:<48} median {statistics.median(times):7.1f} ms  max {max(times):7.1f} ms")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--index", action="store_true")
    index = parser.parse_args().index
    with tempfile.TemporaryDirectory() as folder:
        database = Path(folder) / "db.sqlite"
        engine = prepare_database(database)
        fill(database)
        if index:
            with closing(sqlite3.connect(database)) as connection, connection:
                connection.execute("CREATE INDEX scratch_tag_id ON Hentai_Tag(tag_id)")
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute(
                "INSERT INTO app_run (id, trigger, kind, status, options_json, source_json, "
                "ids_total, saved, skipped, not_found, failed, truncated, queued_at) "
                "VALUES (1, 'api', 'metadata', 'running', '{}', '{}', 0, 0, 0, 0, 0, 0, '')"
            )
        store.add_items(engine, 1, list(range(1, 5001)), False)

        def browse(**given: Any) -> Callable[[], Any]:
            values: dict[str, Any] = {
                "q": None,
                "tags": [],
                "language": None,
                "sort": "id",
                "order": "desc",
                "limit": 50,
                "cursor": None,
            }
            return lambda: catalog.browse(engine, **{**values, **given})

        deep = catalog.browse(
            engine,
            q=None,
            tags=[],
            language=None,
            sort="upload_date",
            order="desc",
            limit=200,
            cursor=None,
        )["next_cursor"]
        print(f"{GALLERIES} galleries, {GALLERIES * LINKS_EACH} links, index={index}")
        timed("browse default (id desc, 50)", browse())
        timed("browse limit 200", browse(limit=200))
        timed("browse sort upload_date", browse(sort="upload_date"))
        timed("browse sort pages asc", browse(sort="pages", order="asc"))
        timed("browse sort title", browse(sort="title"))
        timed("browse sort title asc, limit 200", browse(sort="title", order="asc", limit=200))
        titled = catalog.browse(
            engine,
            q=None,
            tags=[],
            language=None,
            sort="title",
            order="desc",
            limit=200,
            cursor=None,
        )["next_cursor"]
        timed("browse title second page (cursor)", browse(sort="title", cursor=titled))
        timed("browse upload_date second page (cursor)", browse(sort="upload_date", cursor=deep))
        timed("browse q='shoujo' (matches all)", browse(q="shoujo"))
        timed("browse q='title 1999' (rare)", browse(q="title 1999"))
        timed("browse one tag", browse(tags=["tag:tag 7"]))
        timed("browse two tags (AND)", browse(tags=["tag:tag 7", "artist:artist 3"]))
        timed("browse unknown tag", browse(tags=["tag:nope"]))
        timed("browse language", browse(language="english"))
        timed("browse language + tag + q", browse(language="english", tags=["tag:tag 7"], q="1"))
        timed("detail", lambda: catalog.gallery(engine, 12345))
        timed(
            "tags all types, top 50",
            lambda: catalog.tag_counts(engine, kind=None, q=None, limit=50),
        )
        timed(
            "tags artist q='artist 1'",
            lambda: catalog.tag_counts(engine, kind="artist", q="artist 1", limit=50),
        )
        timed("run galleries page of 200", lambda: store.list_items(engine, 1, None, 200, 2500))
        engine.dispose()


if __name__ == "__main__":
    main()
