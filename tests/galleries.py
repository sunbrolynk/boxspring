"""Hentai, Tag and Hentai_Tag rows written straight into a database, as Rust or a hand edit
would, so a test can store values the app itself never writes.
"""

# Standard library
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

# Third party
from sqlalchemy import Engine, event

TagPair = tuple[str, str]
HENTAI_ROW = (
    "INSERT INTO Hentai (id, cover_type, media_id, num_favorites, num_pages, page_types, "
    "scanlator, title_english, title_japanese, title_pretty, upload_date) "
    "VALUES (?, 'j', ?, ?, ?, 'j', ?, ?, ?, ?, ?)"
)


def tag_id(connection: sqlite3.Connection, kind: str, name: str) -> int:
    """The id of the tag kind:name, added with the next free id when it is new."""
    found = connection.execute(
        "SELECT id FROM Tag WHERE type = ? AND name = ?", (kind, name)
    ).fetchone()
    if found is not None:
        return int(found[0])
    (new,) = connection.execute("SELECT coalesce(max(id), 0) + 1 FROM Tag").fetchone()
    connection.execute(
        "INSERT INTO Tag (id, name, type, url) VALUES (?, ?, ?, ?)",
        (new, name, kind, f"/{kind}/{name}/"),
    )
    return int(new)


def add_gallery(
    database: Path,
    gallery_id: int,
    *,
    english: object = "a title",
    japanese: object = None,
    pretty: object = None,
    scanlator: object = None,
    pages: object = 1,
    upload_date: object = "2020-02-02T05:30:21+00:00",
    favorites: object = 0,
    media_id: object = 1,
    tags: Iterable[TagPair] = (),
) -> None:
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute(
            HENTAI_ROW,
            (
                gallery_id,
                media_id,
                favorites,
                pages,
                scanlator,
                english,
                japanese,
                pretty,
                upload_date,
            ),
        )
        connection.executemany(
            "INSERT INTO Hentai_Tag (hentai_id, tag_id) VALUES (?, ?)",
            [(gallery_id, tag_id(connection, kind, name)) for kind, name in tags],
        )


@contextmanager
def statements(engine: Engine) -> Iterator[list[str]]:
    """Every statement the engine sends meanwhile, BEGIN left out."""
    seen: list[str] = []

    def record(*args: Any) -> None:
        if args[2] != "BEGIN":
            seen.append(args[2])

    event.listen(engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", record)
