"""Browse, search and read the stored galleries, and count their tags.

Every value comes from the Rust tables, which an old version or a hand edit may have filled
with anything SQLite takes, so each is checked as it is read: a title that is not text, or a
date that is not a date, is shown as null instead of failing the page. A page of galleries is
two queries, whatever its size: the galleries, then the key tags of all of them at once.
"""

# Standard library
import base64
import binascii
import json
import math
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

Sort = Literal["id", "upload_date", "pages", "title"]
Order = Literal["asc", "desc"]
# The tag types a gallery summary carries, each under its own plural name.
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
# The newest runs a gallery's detail lists.
GALLERY_RUNS = 20


class GalleryNotFoundError(Exception):
    code = "GALLERY_NOT_FOUND"


class CursorError(ValueError):
    """A cursor this listing did not hand out, or one for another sort or order."""

    code = "INVALID_CURSOR"


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _count(value: object) -> int | None:
    return value if is_int_in(value, 0, MAX_SQLITE_INTEGER) else None


def upload_date(value: object) -> str | None:
    """A stored upload_date as RFC 3339 in UTC, null when it is not a date."""
    moment = read_upload_date(value) if isinstance(value, str) else None
    return None if moment is None else moment.isoformat()


def _tags(connection: Connection, ids: Sequence[int], types: Sequence[str] | None) -> list[AnyRow]:
    """The gallery id, type and name of every tag of ids, of types when given, by name."""
    query = (
        select(HentaiTag.hentai_id, Tag.type, Tag.name)
        .join(Tag, Tag.id == HentaiTag.tag_id)
        .where(HentaiTag.hentai_id.in_(ids))
        .order_by(Tag.name)
    )
    if types is not None:
        query = query.where(Tag.type.in_(types))
    return list(connection.execute(query))


def summaries(connection: Connection, rows: Sequence[AnyRow]) -> dict[int, dict[str, Any]]:
    """Each SUMMARY_COLUMNS row as a gallery summary by id, its key tags read in one query."""
    found: dict[int, dict[str, Any]] = {
        row.id: {
            "id": row.id,
            "title_english": _text(row.title_english),
            "title_japanese": _text(row.title_japanese),
            "title_pretty": _text(row.title_pretty),
            "pages": _count(row.num_pages),
            "upload_date": upload_date(row.upload_date),
            **{plural: [] for plural in KEY_TAGS.values()},
        }
        for row in rows
    }
    if found:
        for gallery_id, kind, name in _tags(connection, list(found), list(KEY_TAGS)):
            if isinstance(name, str):
                found[gallery_id][KEY_TAGS[kind]].append(name)
    return found


def _cursor(sort: Sort, order: Order, row: AnyRow) -> str:
    keys = [getattr(row, column.key) for column in SORT_COLUMNS[sort]]
    text = json.dumps([sort, order, *keys], ensure_ascii=False, separators=(",", ":"))
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def _is_key(value: object) -> bool:
    if isinstance(value, float):
        return math.isfinite(value)
    return isinstance(value, str) or is_int_in(value, -MAX_SQLITE_INTEGER - 1, MAX_SQLITE_INTEGER)


def _keys(cursor: str, sort: Sort, order: Order) -> list[Any]:
    """The sort keys of the last row the cursor's page showed; CursorError when it is not one
    this listing handed out for this sort and order.
    """
    try:
        text = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        data = json.loads(text)
    except (ValueError, binascii.Error, RecursionError):
        raise CursorError("the cursor is not one this listing gave out") from None
    width = len(SORT_COLUMNS[sort])
    if not (
        isinstance(data, list)
        and data[:2] == [sort, order]
        and len(data) == 2 + width
        and all(_is_key(key) for key in data[2:])
        and is_row_id(data[-1])
    ):
        raise CursorError("the cursor is not one this listing gave out for this sort and order")
    return data[2:]


def _has_tag(kind: str, name: str) -> ColumnElement[bool]:
    return exists().where(
        HentaiTag.hentai_id == Hentai.id,
        HentaiTag.tag_id.in_(select(Tag.id).where(Tag.type == kind, Tag.name == name)),
    )


def _like(text: str) -> str:
    """text as a LIKE pattern matching it anywhere, its own % and _ taken literally."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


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

    q matches any title anywhere in it, ignoring the case of ASCII letters only (SQLite's
    LIKE). Each tag, written type:name, must be on the gallery with exactly that name; language
    is one language tag's name. upload_date sorts by the stored text, which every writer keeps
    in UTC. title sorts by the pretty title, else the English, else the Japanese, ignoring the
    case of ASCII letters, with galleries that have none last in either order.
    """
    columns = SORT_COLUMNS[sort]
    lead = FIXED_LEAD.get(sort, 0)
    labels = [column for column in columns if isinstance(column, Label)]
    query = select(*SUMMARY_COLUMNS, *labels).limit(limit + 1)
    query = query.order_by(
        *(column.asc() for column in columns[:lead]),
        *(column.asc() if order == "asc" else column.desc() for column in columns[lead:]),
    )
    if cursor is not None:
        keys = _keys(cursor, sort, order)
        rest, rest_keys = tuple_(*columns[lead:]), tuple_(*keys[lead:])
        after = rest > rest_keys if order == "asc" else rest < rest_keys
        if lead:
            fixed, fixed_keys = tuple_(*columns[:lead]), tuple_(*keys[:lead])
            after = or_(fixed > fixed_keys, and_(fixed == fixed_keys, after))
        query = query.where(after)
    if q is not None:
        pattern = _like(q)
        titles = (Hentai.title_english, Hentai.title_japanese, Hentai.title_pretty)
        query = query.where(or_(*(title.like(pattern, escape="\\") for title in titles)))
    for tag in tags:
        kind, _, name = tag.partition(":")
        query = query.where(_has_tag(kind, name))
    if language is not None:
        query = query.where(_has_tag("language", language))
    with engine.connect() as connection:
        rows = connection.execute(query).all()
        page = summaries(connection, rows[:limit])
    more = len(rows) > limit
    return {
        "items": list(page.values()),
        "next_cursor": _cursor(sort, order, rows[limit - 1]) if more else None,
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
        if isinstance(kind, str) and isinstance(name, str):
            grouped[kind].append(name)
    media_id = row.media_id
    return {
        "id": row.id,
        "title_english": _text(row.title_english),
        "title_japanese": _text(row.title_japanese),
        "title_pretty": _text(row.title_pretty),
        "scanlator": _text(row.scanlator),
        "pages": _count(row.num_pages),
        "upload_date": upload_date(row.upload_date),
        "num_favorites": _count(row.num_favorites),
        # Rust stored 0 when it had no media id.
        "media_id": media_id if is_row_id(media_id) else None,
        "tags": dict(grouped),
        "runs": [
            {"run_id": run_id, "status": status, "finished_at": finished_at}
            for run_id, status, finished_at in runs
        ],
    }


def tag_counts(engine: Engine, *, kind: str | None, q: str | None, limit: int) -> dict[str, Any]:
    """Tags with how many galleries carry each, most used first; tags on none are left out."""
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
        .order_by(links.c.galleries.desc(), Tag.type, Tag.name, Tag.id)
        .limit(limit)
    )
    if kind is not None:
        query = query.where(Tag.type == kind)
    if q is not None:
        query = query.where(Tag.name.like(_like(q), escape="\\"))
    with engine.connect() as connection:
        rows = connection.execute(query).all()
    return {
        "items": [
            {"type": kind, "name": name, "galleries": galleries}
            for kind, name, galleries in rows
            if isinstance(kind, str) and isinstance(name, str)
        ]
    }
