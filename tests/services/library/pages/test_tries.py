# Standard library
import logging
import threading
from pathlib import Path

# Third party
import httpx
import pytest

# Internal
from app.services.library import LibraryError, pages
from app.services.library.pages import Pause, page_name
from app.services.nhentai.client import ImageError
from tests.conftest import FakeCdn, FakeClock, ImagesFactory, image_response
from tests.services.library.pages.conftest import CDN, MEDIA, page_url, run, served


def test_every_page_comes_from_i_nhentai_net_first_and_lands_under_its_name(
    make_images: ImagesFactory, clock: FakeClock, tmp_path: Path
) -> None:
    cdn = FakeCdn()
    exts = ["jpg", "png", "gif", "webp"]
    with make_images(cdn) as images:
        names = run(images, tmp_path, exts, clock=clock)
    assert names == [page_name(300000, n, ext) for n, ext in enumerate(exts, 1)]
    assert sorted(cdn.urls) == sorted(
        page_url("https://i.nhentai.net", n, ext) for n, ext in enumerate(exts, 1)
    )
    for n, ext in enumerate(exts, 1):
        assert (tmp_path / names[n - 1]).read_bytes() == served(n, ext)
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(names)


def test_circumvent_load_balancer_never_asks_i_nhentai_net(
    make_images: ImagesFactory, clock: FakeClock, tmp_path: Path
) -> None:
    cdn = FakeCdn()
    cdn.script(page_url(CDN[0], 1), httpx.Response(503))
    with make_images(cdn) as images:
        run(images, tmp_path, ["jpg", "jpg"], clock=clock, circumvent=True)
    assert cdn.urls[0] in (page_url(CDN[0], 1), page_url(CDN[0], 2))
    assert page_url(CDN[1], 1) in cdn.urls
    assert not any("//i.nhentai.net/" in url for url in cdn.urls)


def test_each_page_gets_its_own_server_order(
    make_images: ImagesFactory,
    clock: FakeClock,
    tmp_path: Path,
    servers_in_given_order: list[int],
) -> None:
    with make_images(FakeCdn()) as images:
        run(images, tmp_path, ["jpg"] * 4, clock=clock)
    assert servers_in_given_order == [3, 3, 3, 3]


def test_a_page_gets_three_tries_waiting_as_each_server_asked(
    make_images: ImagesFactory, clock: FakeClock, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cdn = FakeCdn()
    cdn.script(
        page_url("https://i.nhentai.net", 1), httpx.Response(503, headers={"Retry-After": "9"})
    )
    cdn.script(page_url(CDN[0], 1), httpx.Response(429))
    with make_images(cdn) as images:
        run(images, tmp_path, ["jpg"], clock=clock)
    assert cdn.urls == [page_url(s, 1) for s in ("https://i.nhentai.net", CDN[0], CDN[1])]
    assert clock.sleeps == [9.0, 5.0]
    assert (tmp_path / "300000-00001.jpg").read_bytes() == served(1)
    tries = [r for r in caplog.records if r.getMessage().startswith("page try failed")]
    assert [(r.levelno, r.getMessage()) for r in tries] == [
        (
            logging.WARNING,
            "page try failed page=300000-00001.jpg error_type=ImageError "
            f"error={page_url('https://i.nhentai.net', 1)}: HTTP 503",
        ),
        (
            logging.WARNING,
            "page try failed page=300000-00001.jpg error_type=ImageError "
            f"error={page_url(CDN[0], 1)}: HTTP 429",
        ),
    ]


def test_a_page_failing_three_tries_fails_with_the_last_error_and_no_fourth_try(
    make_images: ImagesFactory, clock: FakeClock, tmp_path: Path
) -> None:
    cdn = FakeCdn()
    cdn.broken[f"/galleries/{MEDIA}/1.jpg"] = 500
    with make_images(cdn) as images:
        with pytest.raises(LibraryError, match="1 of 1 pages missing") as caught:
            run(images, tmp_path, ["jpg"], clock=clock)
    assert "failed 3 tries, last: https://i2.nhentai.net/galleries" in str(caught.value)
    assert cdn.urls == [page_url(s, 1) for s in ("https://i.nhentai.net", CDN[0], CDN[1])]
    assert clock.sleeps == [5.0, 5.0]
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    ("cdn_servers", "circumvent", "order"),
    [
        (CDN[:1], True, [CDN[0]] * 3),
        (CDN[:2], True, [CDN[0], CDN[1], CDN[0]]),
        (CDN[:1], False, ["https://i.nhentai.net", CDN[0], "https://i.nhentai.net"]),
    ],
)
def test_the_server_order_cycles_when_there_are_fewer_than_three(
    make_images: ImagesFactory,
    clock: FakeClock,
    tmp_path: Path,
    cdn_servers: list[str],
    circumvent: bool,
    order: list[str],
) -> None:
    cdn = FakeCdn()
    cdn.broken[f"/galleries/{MEDIA}/1.jpg"] = 302
    with make_images(cdn) as images:
        with pytest.raises(LibraryError):
            run(images, tmp_path, ["jpg"], clock=clock, cdn=cdn_servers, circumvent=circumvent)
    assert cdn.urls == [page_url(server, 1) for server in order]
    # A redirect carries no Retry-After, so the next server is tried at once.
    assert clock.sleeps == []


def test_a_server_answer_shaped_like_an_image_but_wrong_counts_as_a_failed_try(
    make_images: ImagesFactory, clock: FakeClock, tmp_path: Path
) -> None:
    cdn = FakeCdn()
    cdn.script(page_url("https://i.nhentai.net", 1), image_response(b"<html>oops</html>"))
    with make_images(cdn) as images:
        run(images, tmp_path, ["jpg"], clock=clock)
    assert cdn.urls == [page_url("https://i.nhentai.net", 1), page_url(CDN[0], 1)]
    assert (tmp_path / "300000-00001.jpg").read_bytes() == served(1)


def test_an_unusable_url_counts_as_a_failed_try_and_the_next_server_is_asked(
    make_images: ImagesFactory, clock: FakeClock, tmp_path: Path
) -> None:
    cdn = FakeCdn()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "i.nhentai.net":
            cdn.requests.append(request)
            raise httpx.InvalidURL("Invalid non-printable ASCII character in URL")
        return cdn(request)

    with make_images(handler) as images:
        run(images, tmp_path, ["jpg"], clock=clock)
    assert cdn.urls == [page_url("https://i.nhentai.net", 1), page_url(CDN[0], 1)]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["300000-00001.jpg"]
    assert clock.sleeps == []


@pytest.mark.parametrize("status", [429, 503])
def test_retry_after_0_means_try_the_next_server_at_once_without_a_pause(
    make_images: ImagesFactory,
    clock: FakeClock,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    status: int,
) -> None:
    cdn = FakeCdn()
    cdn.script(
        page_url("https://i.nhentai.net", 1), httpx.Response(status, headers={"Retry-After": "0"})
    )
    with make_images(cdn) as images:
        run(images, tmp_path, ["jpg"], clock=clock)
    assert cdn.urls == [page_url("https://i.nhentai.net", 1), page_url(CDN[0], 1)]
    assert clock.sleeps == []
    assert "asked to slow down" not in caplog.text
    assert "page try failed" in caplog.text


def test_the_last_error_of_a_page_is_the_cause_of_its_failure(
    make_images: ImagesFactory, clock: FakeClock, tmp_path: Path
) -> None:
    cdn = FakeCdn()
    cdn.broken[f"/galleries/{MEDIA}/1.jpg"] = 500
    with make_images(cdn) as images:
        with pytest.raises(LibraryError, match="failed 3 tries") as caught:
            pages._fetch_page(
                images,
                ["https://i.nhentai.net", *CDN[:2]],
                f"/galleries/{MEDIA}/1.jpg",
                tmp_path / "300000-00001.jpg",
                "jpg",
                Pause(clock.sleep, clock),
                threading.Event(),
            )
    cause = caught.value.__cause__
    assert isinstance(cause, ImageError)
    assert str(cause) == f"{page_url(CDN[1], 1)}: HTTP 500"
