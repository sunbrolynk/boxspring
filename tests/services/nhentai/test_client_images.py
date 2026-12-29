# Standard library
import logging
from collections.abc import Iterator
from pathlib import Path

# Third party
import httpx
import pytest

# Internal
from app.services.library.pages import header_ok
from app.services.nhentai.client import (
    DEFAULT_IMAGE_SERVER,
    MAX_IMAGE_BYTES,
    USER_AGENT,
    ApiResponseError,
    ImageClient,
    ImageError,
    ImageNotFoundError,
    image_servers,
    is_image_server,
)
from tests.conftest import (
    MAGIC,
    ClientFactory,
    FakeClock,
    ImagesFactory,
    image_response,
    json_response,
)
from tests.services.nhentai.test_client import Recorder

PAGE_PATH = "/galleries/1563073/1.jpg"
JPG = MAGIC["jpg"] + b"rest of the page"


def fetch(images: ImageClient, dest: Path, server: str = DEFAULT_IMAGE_SERVER) -> int:
    return images.download(server, PAGE_PATH, dest, header_ok("jpg"))


def leftovers(folder: Path) -> list[str]:
    return sorted(path.name for path in folder.iterdir())


def test_an_image_lands_under_its_name_with_no_key_cookie_or_compression(
    make_images: ImagesFactory, tmp_path: Path
) -> None:
    handler = Recorder(image_response(JPG))
    with make_images(handler) as images:
        assert fetch(images, tmp_path / "1.jpg") == len(JPG)
    assert (tmp_path / "1.jpg").read_bytes() == JPG
    assert leftovers(tmp_path) == ["1.jpg"]
    request = handler.requests[0]
    assert str(request.url) == "https://i.nhentai.net/galleries/1563073/1.jpg"
    assert request.headers["User-Agent"] == USER_AGENT
    assert request.headers["Accept-Encoding"] == "identity"
    assert "Authorization" not in request.headers
    assert "Cookie" not in request.headers


def test_a_cookie_an_image_server_sets_is_never_sent_back(
    make_images: ImagesFactory, tmp_path: Path
) -> None:
    handler = Recorder(
        httpx.Response(
            200,
            headers={"Content-Length": str(len(JPG)), "Set-Cookie": "track=abc; Path=/"},
            content=JPG,
        ),
        image_response(JPG),
    )
    with make_images(handler) as images:
        fetch(images, tmp_path / "1.jpg")
        fetch(images, tmp_path / "2.jpg")
    assert handler.requests[0].headers.get("Cookie") is None
    assert handler.requests[1].headers.get("Cookie") is None


def test_a_404_is_not_found_with_no_retry_hint_and_nothing_left(
    make_images: ImagesFactory, tmp_path: Path
) -> None:
    with make_images(Recorder(httpx.Response(404, text="<html>404</html>"))) as images:
        with pytest.raises(ImageNotFoundError) as caught:
            fetch(images, tmp_path / "1.jpg")
    assert caught.value.retry_after is None
    assert leftovers(tmp_path) == []


def latin1(headers: dict[str, str]) -> list[tuple[bytes, bytes]]:
    """Raw header bytes, so a value such as superscript two reaches the client as sent."""
    return [(key.encode(), value.encode("latin-1")) for key, value in headers.items()]


@pytest.mark.parametrize("status", [429, 500, 503])
@pytest.mark.parametrize(
    ("retry_after", "expected"),
    [
        ({"Retry-After": "7"}, 7.0),
        ({"Retry-After": "0"}, 0.0),
        ({"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}, 5.0),
        ({}, 5.0),
        ({"Retry-After": "60"}, 60.0),
        ({"Retry-After": "600"}, 60.0),
        ({"Retry-After": "-3"}, 5.0),
        ({"Retry-After": "1.5"}, 5.0),
        ({"Retry-After": "\u00b2"}, 5.0),
        # Ten digits is the longest number read; eleven is not a number of seconds at all.
        ({"Retry-After": "9999999999"}, 60.0),
        ({"Retry-After": "99999999999"}, 5.0),
    ],
)
def test_429_and_5xx_say_how_long_to_wait_capped_at_60_seconds(
    make_images: ImagesFactory,
    tmp_path: Path,
    status: int,
    retry_after: dict[str, str],
    expected: float,
) -> None:
    answer = httpx.Response(status, headers=latin1(retry_after))
    with make_images(Recorder(answer)) as images:
        with pytest.raises(ImageError) as caught:
            fetch(images, tmp_path / "1.jpg")
    assert not isinstance(caught.value, ImageNotFoundError)
    assert caught.value.retry_after == expected
    assert leftovers(tmp_path) == []


@pytest.mark.parametrize("status", [201, 204, 206, 301, 302, 304, 307, 400, 403, 418])
def test_any_other_status_fails_without_a_retry_hint_or_following_a_redirect(
    make_images: ImagesFactory, tmp_path: Path, status: int
) -> None:
    handler = Recorder(
        httpx.Response(status, headers={"Location": "https://evil.example/x.jpg"}, content=JPG),
        image_response(JPG),
    )
    with make_images(handler) as images:
        with pytest.raises(ImageError, match=f"HTTP {status}") as caught:
            fetch(images, tmp_path / "1.jpg")
        assert caught.value.retry_after is None
        assert not isinstance(caught.value, ImageNotFoundError)
        assert len(handler.requests) == 1
        assert leftovers(tmp_path) == []
        # The same client still downloads once the server answers 200.
        assert fetch(images, tmp_path / "1.jpg") == len(JPG)


def stream_with(length: str | None, *chunks: bytes) -> httpx.Response:
    headers = {} if length is None else {"Content-Length": length}
    return httpx.Response(200, headers=latin1(headers), content=iter(chunks))


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (stream_with(None, JPG), "no Content-Length"),
        (stream_with("abc", JPG), "no Content-Length"),
        (stream_with("\u00b2", JPG), "no Content-Length"),
        (stream_with("-5", JPG), "no Content-Length"),
        (stream_with("1" * 11, JPG), "no Content-Length"),
        (stream_with("9" * 10, JPG), "outside 1.."),
        (stream_with("0", b""), "outside 1.."),
        (stream_with(str(MAX_IMAGE_BYTES + 1), JPG), "outside 1.."),
        (stream_with("4", JPG), "body longer than Content-Length 4"),
        (stream_with(str(len(JPG) + 1), JPG), f"got {len(JPG)} of {len(JPG) + 1} bytes"),
        (image_response(b"<html>Not an image</html>"), "not the expected image type"),
        (image_response(MAGIC["webp"]), "not the expected image type"),
    ],
)
def test_a_body_that_is_not_the_whole_announced_image_fails_and_leaves_nothing(
    make_images: ImagesFactory, tmp_path: Path, answer: httpx.Response, message: str
) -> None:
    with make_images(Recorder(answer)) as images:
        with pytest.raises(ImageError, match=message) as caught:
            fetch(images, tmp_path / "1.jpg")
    assert caught.value.retry_after is None
    assert leftovers(tmp_path) == []


def test_the_size_check_accepts_one_byte_and_a_body_split_into_chunks(
    make_images: ImagesFactory, tmp_path: Path
) -> None:
    handler = Recorder(
        stream_with("1", b"x"), stream_with(str(len(JPG)), *(bytes([b]) for b in JPG))
    )
    with make_images(handler) as images:
        assert images.download(DEFAULT_IMAGE_SERVER, "/a", tmp_path / "a", lambda _: True) == 1
        # Byte-sized chunks: the header check still sees the first 12 bytes together.
        assert fetch(images, tmp_path / "1.jpg") == len(JPG)
    assert (tmp_path / "1.jpg").read_bytes() == JPG


@pytest.mark.parametrize(("step", "finishes"), [(59.0, True), (61.0, False)])
def test_an_image_has_120_seconds_in_all(
    make_images: ImagesFactory, clock: FakeClock, tmp_path: Path, step: float, finishes: bool
) -> None:
    def slow() -> Iterator[bytes]:
        for chunk in (JPG[:8], JPG[8:]):
            clock.now += step
            yield chunk

    answer = httpx.Response(200, headers={"Content-Length": str(len(JPG))}, content=slow())
    with make_images(Recorder(answer)) as images:
        if finishes:
            assert fetch(images, tmp_path / "1.jpg") == len(JPG)
        else:
            with pytest.raises(ImageError, match="took longer than 120s"):
                fetch(images, tmp_path / "1.jpg")
    assert leftovers(tmp_path) == (["1.jpg"] if finishes else [])


def test_a_transport_error_is_an_image_error_that_hides_the_request(
    make_images: ImagesFactory, tmp_path: Path
) -> None:
    handler = Recorder(httpx.ConnectError("boom"), image_response(JPG))
    with make_images(handler) as images:
        with pytest.raises(ImageError, match="transport error ConnectError") as caught:
            fetch(images, tmp_path / "1.jpg")
        assert caught.value.__cause__ is None and caught.value.__suppress_context__
        assert leftovers(tmp_path) == []
        assert fetch(images, tmp_path / "1.jpg") == len(JPG)


def test_an_unusable_url_is_an_image_error_and_leaves_nothing(
    make_images: ImagesFactory, tmp_path: Path
) -> None:
    handler = Recorder(httpx.InvalidURL("Invalid non-printable ASCII character in URL"))
    with make_images(handler) as images:
        with pytest.raises(ImageError, match="transport error InvalidURL") as caught:
            fetch(images, tmp_path / "1.jpg")
    assert caught.value.retry_after is None
    assert caught.value.__cause__ is None and caught.value.__suppress_context__
    assert leftovers(tmp_path) == []


def test_a_connection_lost_mid_body_leaves_no_part_file(
    make_images: ImagesFactory, tmp_path: Path
) -> None:
    def cut_off() -> Iterator[bytes]:
        yield JPG[:8]
        assert (tmp_path / "1.jpg.part").exists()
        raise httpx.ReadError("connection reset")

    answer = httpx.Response(200, headers={"Content-Length": str(len(JPG))}, content=cut_off())
    with make_images(Recorder(answer)) as images:
        with pytest.raises(ImageError, match="transport error ReadError"):
            fetch(images, tmp_path / "1.jpg")
    assert leftovers(tmp_path) == []


def test_a_stale_regular_part_file_is_replaced(make_images: ImagesFactory, tmp_path: Path) -> None:
    (tmp_path / "1.jpg.part").write_bytes(b"half a page")
    with make_images(Recorder(image_response(JPG))) as images:
        fetch(images, tmp_path / "1.jpg")
    assert leftovers(tmp_path) == ["1.jpg"]
    assert (tmp_path / "1.jpg").read_bytes() == JPG


@pytest.mark.parametrize("kind", ["symlink", "directory"])
@pytest.mark.parametrize("linked", [False, True], ids=["plain-folder", "symlinked-folder"])
def test_a_part_path_that_is_not_a_regular_file_is_refused_before_any_request(
    make_images: ImagesFactory, tmp_path: Path, kind: str, linked: bool
) -> None:
    target = tmp_path / "elsewhere"
    target.write_bytes(b"keep me")
    folder = tmp_path
    if linked:
        (tmp_path / "outside-folder").mkdir()
        folder = tmp_path / "work"
        folder.symlink_to(tmp_path / "outside-folder")
    part = folder / "1.jpg.part"
    if kind == "symlink":
        part.symlink_to(target)
    else:
        part.mkdir()
    handler = Recorder(image_response(JPG))
    with make_images(handler) as images:
        with pytest.raises(FileExistsError):
            fetch(images, folder / "1.jpg")
    assert handler.requests == []
    assert part.is_symlink() if kind == "symlink" else part.is_dir()
    assert target.read_bytes() == b"keep me"
    assert not (folder / "1.jpg").exists()


@pytest.mark.parametrize(
    ("server", "path"),
    [
        ("http://i.nhentai.net", PAGE_PATH),
        ("https://evil.example", PAGE_PATH),
        ("https://i1.nhentai.net.evil.example", PAGE_PATH),
        ("https://i.nhentai.net", "galleries/1/1.jpg"),
        ("https://i.nhentai.net", "@evil.example/1.jpg"),
    ],
)
def test_download_refuses_a_server_or_path_that_fails_the_host_rule(
    make_images: ImagesFactory, tmp_path: Path, server: str, path: str
) -> None:
    handler = Recorder(image_response(JPG))
    with make_images(handler) as images:
        with pytest.raises(ValueError, match="not an image server URL"):
            images.download(server, path, tmp_path / "1.jpg", header_ok("jpg"))
        assert handler.requests == []
        fetch(images, tmp_path / "2.jpg", server="https://i3.nhentai.net")
    assert str(handler.requests[0].url).startswith("https://i3.nhentai.net/")


ONE_LABEL_255 = "https://" + "a" * (255 - len("https://.nhentai.net")) + ".nhentai.net"


@pytest.mark.parametrize(
    "url",
    [
        "https://i.nhentai.net",
        "https://i1.nhentai.net",
        "https://i4.nhentai.net/",
        "https://i1.nhentai.net:443",
        "https://img-cdn-2.nhentai.net",
        ONE_LABEL_255,
    ],
)
def test_https_nhentai_subdomain_origins_are_image_servers(url: str) -> None:
    assert len(ONE_LABEL_255) == 255
    assert is_image_server(url) is True


@pytest.mark.parametrize(
    "url",
    [
        "http://i1.nhentai.net",
        "ftp://i1.nhentai.net",
        "i1.nhentai.net",
        "//i1.nhentai.net",
        "https://https://i1.nhentai.net",
        "https://nhentai.net",
        "https://a.b.nhentai.net",
        "https://evilnhentai.net",
        "https://i1.nhentai.net.evil.com",
        "https://i1.nhentai.net@evil.com",
        "https://user@i1.nhentai.net",
        "https://user:pw@i1.nhentai.net",
        "https://:pw@i1.nhentai.net",
        "https://i1.nhentai.net:8443",
        "https://i1.nhentai.net:99999",
        "https://i1.nhentai.net:x",
        "https://i1.nhentai.net/galleries",
        "https://i1.nhentai.net?x=1",
        "https://i1.nhentai.net#top",
        "https://i_1.nhentai.net",
        "https://[::1]",
        "",
        ONE_LABEL_255.replace("https://", "https://a"),
        None,
        443,
        b"https://i1.nhentai.net",
        ["https://i1.nhentai.net"],
    ],
)
def test_anything_else_is_not_an_image_server(url: object) -> None:
    assert is_image_server(url) is False


def test_image_servers_keeps_valid_entries_and_drops_the_rest_with_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    answer = {
        "image_servers": [
            "https://i1.nhentai.net/",
            "https://i2.nhentai.net",
            "https://i2.nhentai.net.evil.com",
            42,
            "x" * 500,
        ],
        "thumb_servers": ["https://t1.nhentai.net"],
    }
    with caplog.at_level(logging.WARNING):
        assert image_servers(answer) == ["https://i1.nhentai.net", "https://i2.nhentai.net"]
    dropped = [r.getMessage() for r in caplog.records]
    assert len(dropped) == 3
    assert "'https://i2.nhentai.net.evil.com'" in dropped[0]
    assert "entry=42" in dropped[1]
    # %.80r keeps a hostile entry from flooding the log.
    assert "x" * 80 not in dropped[2]


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        ({"image_servers": []}, "no usable image servers"),
        ({"image_servers": ["http://i1.nhentai.net", None]}, "no usable image servers"),
        ({"image_servers": "https://i1.nhentai.net"}, "not a cdn answer"),
        ({"thumb_servers": ["https://t1.nhentai.net"]}, "not a cdn answer"),
        (["https://i1.nhentai.net"], "not a cdn answer"),
        (None, "not a cdn answer"),
    ],
)
def test_a_cdn_answer_without_a_usable_server_fails(answer: object, message: str) -> None:
    with pytest.raises(ApiResponseError, match=message):
        image_servers(answer)


def test_the_client_asks_cdn_once_and_logs_a_failure_by_class(
    make_client: ClientFactory, caplog: pytest.LogCaptureFixture
) -> None:
    good = Recorder(json_response({"image_servers": ["https://i1.nhentai.net"]}))
    with make_client(good) as client:
        assert client.image_servers() == ["https://i1.nhentai.net"]
    assert [str(r.url) for r in good.requests] == ["https://nhentai.net/api/v2/cdn"]

    with make_client(Recorder(json_response({"image_servers": []}))) as client:
        with pytest.raises(ApiResponseError):
            client.image_servers()
    assert "image servers failed error_type=ApiResponseError error=cdn: no usable" in caplog.text


# Entries urlsplit would otherwise clean up or read as an empty query or fragment.
CONTROL_OR_EMPTY_SUFFIX = [
    "https://i1.nhentai.net\n",
    "https://i1.nhentai.net\r",
    "https://i1.nhen\ttai.net",
    "https://i1.nhentai.net/?",
    "https://i1.nhentai.net#",
    "https://i1.nhentai.net/#",
    " https://i1.nhentai.net",
    "https://i1.nhentai.net\x00",
    "https://i1.nhentai.net?a=1",
    "https://i1.nhentai.net\x7f",
    "https://i1.nhentai.net\u00a0",
    # Kelvin sign: lower() turns it into "k", so only the ASCII check refuses it.
    "https://\u212a1.nhentai.net",
]
CLEAN = ["https://i1.nhentai.net", "https://i1.nhentai.net/", "https://i.nhentai.net:443"]


@pytest.mark.parametrize("url", CONTROL_OR_EMPTY_SUFFIX)
def test_control_characters_spaces_and_empty_query_or_fragment_are_not_image_servers(
    url: str,
) -> None:
    assert is_image_server(url) is False


@pytest.mark.parametrize("url", CLEAN)
def test_clean_origins_stay_image_servers(url: str) -> None:
    assert is_image_server(url) is True


def test_image_servers_drops_control_and_empty_suffix_entries_and_keeps_clean_ones(
    caplog: pytest.LogCaptureFixture,
) -> None:
    answer = {"image_servers": [*CONTROL_OR_EMPTY_SUFFIX, *CLEAN]}
    with caplog.at_level(logging.WARNING):
        servers = image_servers(answer)
    assert servers == [
        "https://i1.nhentai.net",
        "https://i1.nhentai.net",
        "https://i.nhentai.net:443",
    ]
    assert len(caplog.records) == len(CONTROL_OR_EMPTY_SUFFIX)
    with pytest.raises(ApiResponseError, match="no usable image servers"):
        image_servers({"image_servers": CONTROL_OR_EMPTY_SUFFIX})
