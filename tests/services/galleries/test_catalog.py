# Standard library
import base64
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

# Third party
import pytest
from sqlalchemy import Engine, event

# Internal
from app.db.adopt import prepare_database
from app.services.galleries import catalog
from app.services.galleries.catalog import CursorError, GalleryNotFoundError
from tests.galleries import add_gallery

RUN_ITEM = (
    "INSERT INTO app_run_item (run_id, gallery_id, position, status, error, finished_at) "
    "VALUES (?, ?, 0, ?, NULL, ?)"
)


@pytest.fixture
def database(tmp_path: Path) -> Path:
    return tmp_path / "db.sqlite"


@pytest.fixture
def engine(database: Path) -> Iterator[Engine]:
    engine = prepare_database(database)
    yield engine
    engine.dispose()


def browse(engine: Engine, **given: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "q": None,
        "tags": [],
        "language": None,
        "sort": "id",
        "order": "desc",
        "limit": 50,
        "cursor": None,
    }
    return catalog.browse(engine, **{**values, **given})


def ids(engine: Engine, **given: Any) -> list[int]:
    return [item["id"] for item in browse(engine, **given)["items"]]


def walk(engine: Engine, **given: Any) -> list[int]:
    """Every id the listing gives, page by page through its cursors, up to 100 pages."""
    seen: list[int] = []
    cursor = None
    for _ in range(100):
        page = browse(engine, cursor=cursor, **given)
        seen += [item["id"] for item in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            return seen
    raise AssertionError(f"still paging after 100 pages: {seen[:20]}")


def encoded(data: object) -> str:
    return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")


def test_a_summary_carries_the_titles_size_date_and_only_the_key_tags_by_name(
    engine: Engine, database: Path
) -> None:
    add_gallery(
        database,
        7,
        english="English",
        japanese="日本語",
        pretty="Pretty",
        pages=12,
        tags=[
            ("artist", "zed"),
            ("artist", "amy"),
            ("group", "circle"),
            ("parody", "original"),
            ("language", "translated"),
            ("language", "english"),
            ("tag", "full color"),
            ("character", "someone"),
            ("category", "doujinshi"),
        ],
    )
    assert browse(engine)["items"] == [
        {
            "id": 7,
            "title_english": "English",
            "title_japanese": "日本語",
            "title_pretty": "Pretty",
            "pages": 12,
            "upload_date": "2020-02-02T05:30:21+00:00",
            "artists": ["amy", "zed"],
            "groups": ["circle"],
            "parodies": ["original"],
            "languages": ["english", "translated"],
        }
    ]


def test_a_gallery_with_no_tags_has_empty_tag_lists(engine: Engine, database: Path) -> None:
    add_gallery(database, 7)
    (item,) = browse(engine)["items"]
    assert (item["artists"], item["groups"], item["parodies"], item["languages"]) == (
        [],
        [],
        [],
        [],
    )
    assert catalog.gallery(engine, 7)["tags"] == {}


def test_values_stored_in_a_form_that_cannot_be_read_are_null(
    engine: Engine, database: Path
) -> None:
    add_gallery(
        database,
        7,
        english=b"A",
        japanese=b"\x00",
        pretty=None,
        scanlator=b"x",
        pages="many",
        upload_date="yesterday",
        favorites=-1,
        media_id=0,
    )
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO Tag (id, name, type, url) VALUES (50, x'41', 'artist', ''), "
            "(51, 'b', x'41', '')"
        )
        connection.exec_driver_sql("INSERT INTO Hentai_Tag VALUES (7, 50), (7, 51)")
    (item,) = browse(engine)["items"]
    assert (item["title_english"], item["title_japanese"], item["title_pretty"]) == (None,) * 3
    assert (item["pages"], item["upload_date"], item["artists"]) == (None, None, [])
    detail = catalog.gallery(engine, 7)
    assert (detail["scanlator"], detail["num_favorites"], detail["media_id"]) == (None,) * 3
    assert detail["tags"] == {}
    assert catalog.tag_counts(engine, kind=None, q=None, limit=50) == {"items": []}


@pytest.mark.parametrize(
    ("stored", "shown"),
    [
        ("2020-02-02T05:30:21+00:00", "2020-02-02T05:30:21+00:00"),
        ("2020-02-02T05:30:21Z", "2020-02-02T05:30:21+00:00"),
        ("2020-02-02T05:30:21", "2020-02-02T05:30:21+00:00"),
        ("2020-02-02 05:30:21", "2020-02-02T05:30:21+00:00"),
        ("2020-02-02T14:30:21+09:00", "2020-02-02T05:30:21+00:00"),
        ("2020-02-01T20:30:21-09:00", "2020-02-02T05:30:21+00:00"),
        ("2020-02-02T05:30:21.250+00:00", "2020-02-02T05:30:21.250000+00:00"),
        ("2020-02-02", "2020-02-02T00:00:00+00:00"),
        ("yesterday", None),
        ("", None),
        ("0001-01-01T00:00:00+01:00", None),
        (1580621421, None),
        (20200202, None),
        (b"2020-02-02", None),
        (None, None),
    ],
)
def test_upload_date_is_rfc_3339_in_utc_and_null_when_it_is_not_a_date(
    tokyo_time: None, stored: object, shown: str | None
) -> None:
    assert catalog.upload_date(stored) == shown


def test_the_stored_upload_date_forms_reach_the_answer(engine: Engine, database: Path) -> None:
    add_gallery(database, 7, upload_date="2020-02-02T14:30:21+09:00")
    add_gallery(database, 8, upload_date="nonsense")
    assert [item["upload_date"] for item in browse(engine)["items"]] == [
        None,
        "2020-02-02T05:30:21+00:00",
    ]
    assert catalog.gallery(engine, 7)["upload_date"] == "2020-02-02T05:30:21+00:00"


@pytest.fixture
def titled(engine: Engine, database: Path) -> Engine:
    add_gallery(database, 1, english="Shousho no Shoujo", japanese="床初の少女", pretty="Shousho")
    add_gallery(database, 2, english="Packaging Girl", japanese=None, pretty="Konpou Shoujo")
    add_gallery(database, 3, english="100% Pure_Love", japanese="(C97) [○蜜柑]", pretty=None)
    add_gallery(database, 4, english="Ане", japanese=None, pretty=None)
    return engine


@pytest.mark.parametrize(
    ("q", "found"),
    [
        ("shousho", [1]),
        ("SHOUJO", [2, 1]),
        ("konpou", [2]),
        ("少女", [1]),
        ("○蜜柑", [3]),
        ("Ане", [4]),
        ("%", [3]),
        ("_", [3]),
        ("0% P", [3]),
        ("e_L", [3]),
        ("e%L", []),
        ("nothing like it", []),
    ],
)
def test_q_matches_any_title_anywhere_ignoring_ascii_case_and_taking_wildcards_literally(
    titled: Engine, q: str, found: list[int]
) -> None:
    assert ids(titled, q=q) == found


@pytest.fixture
def tagged(engine: Engine, database: Path) -> Engine:
    add_gallery(database, 1, tags=[("tag", "x"), ("artist", "y"), ("language", "english")])
    add_gallery(database, 2, tags=[("tag", "x"), ("language", "japanese")])
    add_gallery(database, 3, tags=[("artist", "x"), ("artist", "y")])
    add_gallery(database, 4)
    return engine


@pytest.mark.parametrize(
    ("tags", "found"),
    [
        (["tag:x"], [2, 1]),
        (["artist:y"], [3, 1]),
        (["tag:x", "artist:y"], [1]),
        (["artist:y", "tag:x"], [1]),
        (["artist:x", "artist:y"], [3]),
        (["tag:x", "tag:x"], [2, 1]),
        (["tag:X"], []),
        (["tag:x "], []),
        (["group:x"], []),
        (["tag:nobody has this"], []),
        (["tag:x", "tag:nobody has this"], []),
    ],
)
def test_every_tag_given_must_be_on_the_gallery_by_type_and_exact_name(
    tagged: Engine, tags: list[str], found: list[int]
) -> None:
    assert ids(tagged, tags=tags) == found


def test_language_is_one_language_tag_and_combines_with_the_other_filters(
    tagged: Engine,
) -> None:
    assert ids(tagged, language="english") == [1]
    assert ids(tagged, language="japanese") == [2]
    assert ids(tagged, language="x") == []
    assert ids(tagged, language="japanese", tags=["artist:y"]) == []
    assert ids(tagged, language="english", q="a title") == [1]
    assert ids(tagged, language="english", q="other") == []


@pytest.fixture
def sortable(engine: Engine, database: Path) -> Engine:
    for gallery_id, pages, date in [
        (1, 30, "2021-01-01T00:00:00+00:00"),
        (2, 10, "2023-01-01T00:00:00+00:00"),
        (3, 30, "2022-01-01T00:00:00+00:00"),
        (4, 20, "2022-01-01T00:00:00+00:00"),
        (5, 10, "2020-01-01T00:00:00+00:00"),
    ]:
        add_gallery(database, gallery_id, pages=pages, upload_date=date)
    return engine


@pytest.mark.parametrize(
    ("sort", "order", "found"),
    [
        ("id", "desc", [5, 4, 3, 2, 1]),
        ("id", "asc", [1, 2, 3, 4, 5]),
        ("pages", "desc", [3, 1, 4, 5, 2]),
        ("pages", "asc", [2, 5, 4, 1, 3]),
        ("upload_date", "desc", [2, 4, 3, 1, 5]),
        ("upload_date", "asc", [5, 1, 3, 4, 2]),
    ],
)
@pytest.mark.parametrize("limit", [1, 2, 4, 5, 6])
def test_every_page_size_walks_the_whole_order_once_with_ties_broken_by_id(
    sortable: Engine, sort: str, order: str, found: list[int], limit: int
) -> None:
    assert ids(sortable, sort=sort, order=order, limit=50) == found
    assert walk(sortable, sort=sort, order=order, limit=limit) == found


def test_a_page_exactly_full_is_the_last_and_one_more_row_gives_a_cursor(
    engine: Engine, database: Path
) -> None:
    assert browse(engine) == {"items": [], "next_cursor": None}
    for gallery_id in (1, 2, 3):
        add_gallery(database, gallery_id)
    assert browse(engine, limit=3)["next_cursor"] is None
    page = browse(engine, limit=2)
    assert [item["id"] for item in page["items"]] == [3, 2]
    last = browse(engine, limit=2, cursor=page["next_cursor"])
    assert last == {"items": [last["items"][0]], "next_cursor": None}
    assert last["items"][0]["id"] == 1


def test_a_cursor_keeps_its_filters_place(engine: Engine, database: Path) -> None:
    for gallery_id in range(1, 7):
        add_gallery(database, gallery_id, tags=[("tag", "even")] if gallery_id % 2 == 0 else [])
    assert walk(engine, tags=["tag:even"], limit=1) == [6, 4, 2]


GOOD = ["pages", "desc", 10, 5]


@pytest.mark.parametrize(
    "cursor",
    [
        "not base64 at all!",
        "AAAA",
        encoded("pages"),
        encoded({"sort": "pages"}),
        encoded([]),
        encoded(["id", "desc", 10, 2]),
        encoded(["pages", "asc", 10, 2]),
        encoded(["pages", "desc", 2]),
        encoded(["pages", "desc", 10, 2, 2]),
        encoded(["pages", "desc", 10, 0]),
        encoded(["pages", "desc", 10, -2]),
        encoded(["pages", "desc", 10, "2"]),
        encoded(["pages", "desc", 10, True]),
        encoded(["pages", "desc", 10, 2.0]),
        encoded(["pages", "desc", 10, 2**63]),
        encoded(["pages", "desc", None, 2]),
        encoded(["pages", "desc", True, 2]),
        encoded(["pages", "desc", [10], 2]),
        encoded(["pages", "desc", 2**64, 2]),
        base64.urlsafe_b64encode(b'["pages","desc",NaN,2]').decode(),
        base64.urlsafe_b64encode(b'["pages","desc",10,2]\xff').decode(),
        base64.urlsafe_b64encode(b"[" * 100_000).decode(),
    ],
)
def test_a_cursor_this_listing_did_not_give_out_is_refused(sortable: Engine, cursor: str) -> None:
    assert ids(sortable, sort="pages", cursor=encoded(GOOD)) == [2]
    with pytest.raises(CursorError):
        browse(sortable, sort="pages", cursor=cursor)


@pytest.mark.parametrize(
    ("sort", "cursor", "found"),
    [
        ("pages", ["pages", "desc", 10.5, 9], [5, 2]),
        ("upload_date", ["upload_date", "desc", "2022", 9], [1, 5]),
        ("id", ["id", "desc", 3], [2, 1]),
        ("pages", ["pages", "desc", 30, 2**63 - 1], [3, 1, 4, 5, 2]),
    ],
)
def test_a_well_formed_cursor_continues_after_its_keys(
    sortable: Engine, sort: str, cursor: list[object], found: list[int]
) -> None:
    assert ids(sortable, sort=sort, cursor=encoded(cursor)) == found


@pytest.fixture
def statements(engine: Engine) -> Iterator[list[str]]:
    seen: list[str] = []

    def record(*args: Any) -> None:
        if args[2] != "BEGIN":
            seen.append(args[2])

    event.listen(engine, "before_cursor_execute", record)
    yield seen
    event.remove(engine, "before_cursor_execute", record)


@pytest.mark.parametrize("galleries", [1, 3, 40])
def test_a_page_is_two_queries_however_many_galleries_and_tags_it_holds(
    engine: Engine, database: Path, statements: list[str], galleries: int
) -> None:
    for gallery_id in range(1, galleries + 1):
        add_gallery(
            database,
            gallery_id,
            tags=[("artist", f"a{gallery_id}"), ("group", "g"), ("tag", "t"), ("language", "l")],
        )
    page = browse(engine, tags=["tag:t"], language="l", q="title", sort="pages")
    assert len(page["items"]) == galleries
    assert all(item["artists"] == [f"a{item['id']}"] for item in page["items"])
    assert len(statements) == 2


def test_the_detail_has_every_tag_by_type_and_the_stored_numbers(
    engine: Engine, database: Path
) -> None:
    add_gallery(
        database,
        7,
        english="E",
        japanese="J",
        pretty="P",
        scanlator="S",
        pages=19,
        favorites=3897,
        media_id=2850999,
        tags=[("tag", "b"), ("tag", "a"), ("artist", "z"), ("category", "manga")],
    )
    assert catalog.gallery(engine, 7) == {
        "id": 7,
        "title_english": "E",
        "title_japanese": "J",
        "title_pretty": "P",
        "scanlator": "S",
        "pages": 19,
        "upload_date": "2020-02-02T05:30:21+00:00",
        "num_favorites": 3897,
        "media_id": 2850999,
        "tags": {"tag": ["a", "b"], "artist": ["z"], "category": ["manga"]},
        "runs": [],
    }


def test_an_unknown_gallery_is_not_found(engine: Engine) -> None:
    with pytest.raises(GalleryNotFoundError, match="gallery 7 is not in the database"):
        catalog.gallery(engine, 7)


def test_the_detail_lists_the_newest_20_runs_that_took_the_gallery(
    engine: Engine, database: Path
) -> None:
    add_gallery(database, 7)
    with engine.begin() as connection:
        for run_id in range(1, 23):
            connection.exec_driver_sql(
                RUN_ITEM, (run_id, 7, "saved", f"2026-12-{run_id:02}T00:00:00+00:00")
            )
        connection.exec_driver_sql(RUN_ITEM, (30, 8, "failed", None))
        connection.exec_driver_sql(RUN_ITEM, (31, 7, "pending", None))
    runs = catalog.gallery(engine, 7)["runs"]
    assert len(runs) == 20
    assert runs[0] == {"run_id": 31, "status": "pending", "finished_at": None}
    assert runs[1] == {"run_id": 22, "status": "saved", "finished_at": "2026-12-22T00:00:00+00:00"}
    assert runs[-1]["run_id"] == 4


@pytest.fixture
def counted(engine: Engine, database: Path) -> Engine:
    add_gallery(database, 1, tags=[("tag", "big breasts"), ("artist", "big"), ("tag", "solo")])
    add_gallery(database, 2, tags=[("tag", "big breasts"), ("language", "english")])
    add_gallery(database, 3, tags=[("tag", "big breasts"), ("artist", "big")])
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO Tag (id, name, type, url) VALUES (900, 'unused', 'tag', '/tag/unused/')"
        )
    return engine


def tag_counts(engine: Engine, **given: Any) -> list[tuple[str, str, int]]:
    values: dict[str, Any] = {"kind": None, "q": None, "limit": 50, **given}
    return [
        (item["type"], item["name"], item["galleries"])
        for item in catalog.tag_counts(engine, **values)["items"]
    ]


def test_tags_are_counted_most_used_first_and_unused_ones_are_left_out(counted: Engine) -> None:
    assert tag_counts(counted) == [
        ("tag", "big breasts", 3),
        ("artist", "big", 2),
        ("language", "english", 1),
        ("tag", "solo", 1),
    ]
    assert tag_counts(counted, limit=2) == [("tag", "big breasts", 3), ("artist", "big", 2)]


def test_tags_filter_by_type_and_by_a_name_substring(counted: Engine) -> None:
    assert tag_counts(counted, kind="artist") == [("artist", "big", 2)]
    assert tag_counts(counted, q="BIG") == [("tag", "big breasts", 3), ("artist", "big", 2)]
    assert tag_counts(counted, q="g b") == [("tag", "big breasts", 3)]
    assert tag_counts(counted, q="%") == []
    assert tag_counts(counted, kind="artist", q="breasts") == []


@pytest.fixture
def titles(engine: Engine, database: Path) -> Engine:
    for gallery_id, english, japanese, pretty in [
        (1, "zulu", None, "Bravo"),
        (2, "Alpha", None, None),
        (3, None, None, None),
        (4, None, "charlie", None),
        (5, "x", None, "bravo"),
        (6, None, None, None),
        (7, "DELTA", "a", None),
    ]:
        add_gallery(database, gallery_id, english=english, japanese=japanese, pretty=pretty)
    return engine


@pytest.mark.parametrize(
    ("order", "found"),
    [("asc", [2, 1, 5, 4, 7, 3, 6]), ("desc", [7, 4, 5, 1, 2, 6, 3])],
)
@pytest.mark.parametrize("limit", [1, 2, 3, 5, 7, 8])
def test_title_sorts_pretty_then_english_then_japanese_ignoring_case_untitled_last(
    titles: Engine, order: str, found: list[int], limit: int
) -> None:
    assert ids(titles, sort="title", order=order) == found
    assert walk(titles, sort="title", order=order, limit=limit) == found


@pytest.mark.parametrize(
    ("order", "cursor", "found"),
    [
        ("asc", [0, "bravo", 1], [5, 4, 7, 3, 6]),
        ("asc", [1, "", 3], [6]),
        ("desc", [0, "bravo", 5], [1, 2, 6, 3]),
        ("desc", [1, "", 6], [3]),
    ],
)
def test_a_title_cursor_continues_across_the_untitled_galleries(
    titles: Engine, order: str, cursor: list[object], found: list[int]
) -> None:
    assert (
        ids(titles, sort="title", order=order, cursor=encoded(["title", order, *cursor])) == found
    )


def test_a_title_cursor_needs_its_three_keys(titles: Engine) -> None:
    with pytest.raises(CursorError):
        browse(titles, sort="title", cursor=encoded(["title", "desc", "bravo", 5]))
