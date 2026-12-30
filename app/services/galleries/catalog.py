"""Browse, search and read the stored galleries, and count their tags.

The Rust tables may hold hand-edited values, so a title, number or date of the wrong type is
shown as null and a tag whose type or name is not text is left out.
"""

# Standard library
import base64
import json
from collections import defaultdict
from collections.abc import Sequence
from typing import Any, Literal

# Third party
from sqlalchemy import Connection, Engine, Label, Row, and_, case, exists, func, or_, select, tuple_
from sqlalchemy.sql.elements import ColumnElement

# Internal
from app.core.validation import MAX_SQLITE_INTEGER, is_int_in, is_row_id
from app.db.app_models import AppRunItem
from app.db.models import Hentai, HentaiTag, Tag
from app.services.nhentai.gallery import read_upload_date
from app.services.nhentai.validation import is_gallery_id

Sort = Literal["id", "upload_date", "pages", "title"]
Order = Literal["asc", "desc"]
KEY_TAGS = {"artist": "artists", "group": "groups", "parody": "parodies", "language": "languages"}
# SQLite's lower() folds the letters A to Z only.
_TITLE = func.lower(func.coalesce(Hentai.title_pretty, Hentai.title_english, Hentai.title_japanese))
# The keys each sort orders by, the id last so every row has its own place.
SORT_COLUMNS: dict[str, tuple[Any, ...]] = {
    "id": (Hentai.id,),
    "upload_date": (Hentai.upload_date, Hentai.id),
    "pages": (Hentai.num_pages, Hentai.id),
    "title": (
        case((_TITLE.is_(None), 1), else_=0).label("untitled"),
        func.coalesce(_TITLE, "").label("title_key"),
        Hentai.id,
    ),
}
# How many leading keys sort ascending whatever the order: untitled galleries go last in both.
FIXED_LEAD = {"title": 1}
SUMMARY_COLUMNS = (
    Hentai.id,
    Hentai.title_english,
    Hentai.title_japanese,
    Hentai.title_pretty,
    Hentai.num_pages,
    Hentai.upload_date,
)
AnyRow = Row[*tuple[Any, ...]]
GALLERY_RUNS = 20
BAD_CURSOR = "the cursor is malformed, or for another sort or order"


class GalleryNotFoundError(Exception):
    code = "GALLERY_NOT_FOUND"


class CursorError(ValueError):
    """A cursor that is malformed, for another sort or order, or names a gallery now gone."""

    code = "INVALID_CURSOR"


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _count(value: object) -> int | None:
    return value if is_int_in(value, 0, MAX_SQLITE_INTEGER) else None


def upload_date(value: object) -> str | None:
    """A stored upload_date as RFC 3339 in UTC, null when it is not a date."""
    moment = read_upload_date(value)
    return None if moment is None else moment.isoformat()


def _common(row: AnyRow) -> dict[str, Any]:
    """The fields a summary and a detail both show, from a row holding SUMMARY_COLUMNS."""
    return {
        "id": row.id,
        "title_english": _text(row.title_english),
        "title_japanese": _text(row.title_japanese),
        "title_pretty": _text(row.title_pretty),
        "pages": _count(row.num_pages),
        "upload_date": upload_date(row.upload_date),
    }


def _tags(connection: Connection, ids: Sequence[int], types: Sequence[str] | None) -> list[AnyRow]:
    """The gallery id, type and name of every text tag of ids, of types when given, by name."""
    query = (
        select(HentaiTag.hentai_id, Tag.type, Tag.name)
        .join(Tag, Tag.id == HentaiTag.tag_id)
        .where(
            HentaiTag.hentai_id.in_(ids),
            func.typeof(Tag.type) == "text",
            func.typeof(Tag.name) == "text",
        )
        .order_by(Tag.name)
    )
    if types is not None:
        query = query.where(Tag.type.in_(types))
    return list(connection.execute(query))


def _summaries(connection: Connection, rows: Sequence[AnyRow]) -> dict[int, dict[str, Any]]:
    """Each row as a gallery summary by id, the key tags of all of them read in one query."""
    found = {row.id: {**_common(row), **{key: [] for key in KEY_TAGS.values()}} for row in rows}
    if found:
        for gallery_id, kind, name in _tags(connection, list(found), list(KEY_TAGS)):
            found[gallery_id][KEY_TAGS[kind]].append(name)
    return found


def summaries_of(connection: Connection, ids: Sequence[int]) -> dict[int, dict[str, Any]]:
    """The summary of each of ids that is in the database, by id."""
    rows = connection.execute(select(*SUMMARY_COLUMNS).where(Hentai.id.in_(ids))).all()
    return _summaries(connection, rows)


def _cursor(sort: Sort, order: Order, gallery_id: int) -> str:
    text = json.dumps([sort, order, gallery_id], separators=(",", ":"))
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def _cursor_id(cursor: str, sort: Sort, order: Order) -> int:
    """The id of the last gallery the cursor's page showed; CursorError when the cursor is
    malformed or for another sort or order.
    """
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    except (ValueError, RecursionError):
        raise CursorError(BAD_CURSOR) from None
    if not (isinstance(data, list) and len(data) == 3 and data[:2] == [sort, order]):
        raise CursorError(BAD_CURSOR)
    gallery_id = data[2]
    if not is_row_id(gallery_id):
        raise CursorError(BAD_CURSOR)
    return gallery_id


def _keys(connection: Connection, sort: Sort, gallery_id: int) -> tuple[Any, ...]:
    """The sort keys of the cursor's gallery as stored now."""
    row = connection.execute(select(*SORT_COLUMNS[sort]).where(Hentai.id == gallery_id)).first()
    if row is None:
        raise CursorError("the cursor's gallery is no longer in the database")
    return tuple(row)


def _has_tag(kind: str, name: str) -> ColumnElement[bool]:
    return exists().where(
        HentaiTag.hentai_id == Hentai.id,
        HentaiTag.tag_id.in_(select(Tag.id).where(Tag.type == kind, Tag.name == name)),
    )


def browse(
    engine: Engine,
    *,
    q: str | None,
    tags: Sequence[str],
    language: str | None,
    sort: Sort,
    order: Order,
    limit: int,
    cursor: str | None,
) -> dict[str, Any]:
    """A page of gallery summaries and the cursor for the next, None on the last page.

    q and the title sort fold the case of ASCII letters only (SQLite's LIKE and lower()). Each
    tag, written type:name, must be on the gallery with exactly that name.
    """
    after_id = None if cursor is None else _cursor_id(cursor, sort, order)
    columns = SORT_COLUMNS[sort]
    lead = FIXED_LEAD.get(sort, 0)
    labels = [column for column in columns if isinstance(column, Label)]
    query = select(*SUMMARY_COLUMNS, *labels).limit(limit + 1)
    query = query.order_by(
        *(column.asc() for column in columns[:lead]),
        *(column.asc() if order == "asc" else column.desc() for column in columns[lead:]),
    )
    if q is not None:
        titles = (Hentai.title_english, Hentai.title_japanese, Hentai.title_pretty)
        query = query.where(or_(*(title.contains(q, autoescape=True) for title in titles)))
    for tag in tags:
        kind, _, name = tag.partition(":")
        query = query.where(_has_tag(kind, name))
    if language is not None:
        query = query.where(_has_tag("language", language))
    with engine.connect() as connection:
        if after_id is not None:
            keys = _keys(connection, sort, after_id)
            rest, rest_keys = tuple_(*columns[lead:]), tuple_(*keys[lead:])
            after = rest > rest_keys if order == "asc" else rest < rest_keys
            if lead:
                fixed, fixed_keys = tuple_(*columns[:lead]), tuple_(*keys[:lead])
                after = or_(fixed > fixed_keys, and_(fixed == fixed_keys, after))
            query = query.where(after)
        rows = connection.execute(query).all()
        page = _summaries(connection, rows[:limit])
    more = len(rows) > limit
    return {
        "items": list(page.values()),
        "next_cursor": _cursor(sort, order, rows[limit - 1].id) if more else None,
    }


def gallery(engine: Engine, gallery_id: int) -> dict[str, Any]:
    """One gallery with all its tags by type and the newest runs that took it."""
    with engine.connect() as connection:
        row = connection.execute(select(Hentai).where(Hentai.id == gallery_id)).first()
        if row is None:
            raise GalleryNotFoundError(f"gallery {gallery_id} is not in the database")
        tags = _tags(connection, [gallery_id], None)
        runs = connection.execute(
            select(AppRunItem.run_id, AppRunItem.status, AppRunItem.finished_at)
            .where(AppRunItem.gallery_id == gallery_id)
            .order_by(AppRunItem.run_id.desc())
            .limit(GALLERY_RUNS)
        ).all()
    grouped: dict[str, list[str]] = defaultdict(list)
    for _, kind, name in tags:
        grouped[kind].append(name)
    media_id = row.media_id
    return {
        **_common(row),
        "scanlator": _text(row.scanlator),
        "num_favorites": _count(row.num_favorites),
        # Rust stored 0 when it had no media id.
        "media_id": media_id if is_gallery_id(media_id) else None,
        "tags": dict(grouped),
        "runs": [
            {"run_id": run_id, "status": status, "finished_at": finished_at}
            for run_id, status, finished_at in runs
        ],
    }


def tag_counts(engine: Engine, *, kind: str | None, q: str | None, limit: int) -> dict[str, Any]:
    """Text tags with how many galleries carry each, most used first; tags on none are left
    out.
    """
    # Counted per tag id before the join: Hentai_Tag has no index on tag_id, and one grouping
    # pass over it is faster than grouping the joined rows.
    links = (
        select(HentaiTag.tag_id, func.count().label("galleries"))
        .group_by(HentaiTag.tag_id)
        .subquery()
    )
    query = (
        select(Tag.type, Tag.name, links.c.galleries)
        .join(links, links.c.tag_id == Tag.id)
        .where(func.typeof(Tag.type) == "text", func.typeof(Tag.name) == "text")
        .order_by(links.c.galleries.desc(), Tag.type, Tag.name, Tag.id)
        .limit(limit)
    )
    if kind is not None:
        query = query.where(Tag.type == kind)
    if q is not None:
        query = query.where(Tag.name.contains(q, autoescape=True))
    with engine.connect() as connection:
        rows = connection.execute(query).all()
    return {
        "items": [
            {"type": kind, "name": name, "galleries": galleries} for kind, name, galleries in rows
        ]
    }
