# Standard library
import threading
from collections.abc import Iterator
from contextlib import ExitStack

# Third party
import httpx
import pytest

# Internal
from app.core.config import SecretStr
from app.services.nhentai.client import (
    BLOCKED_SECONDS,
    ApiKeyError,
    BlockedError,
    Endpoint,
    KeyState,
    NhentaiClient,
    Pacer,
    PacingWaitError,
    RateLimitedError,
)
from tests.conftest import API_KEY, FakeClock, json_response

GALLERY_GAP, SEARCH_GAP = 60 / 20, 60 / 10
KEYED_GALLERY_GAP = 60 / 45


class Answers:
    """Answers in order, the last one repeated; records each request path."""

    def __init__(self, *answers: httpx.Response | Exception) -> None:
        self.answers = list(answers)
        self.paths: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.paths.append(request.url.path.removeprefix("/api/v2/"))
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture
def stack() -> Iterator[ExitStack]:
    with ExitStack() as stack:
        yield stack


def client(
    stack: ExitStack, pacer: Pacer, handler: Answers, clock: FakeClock, key: str | None = None
) -> NhentaiClient:
    return stack.enter_context(
        NhentaiClient(
            SecretStr(key) if key else None,
            pacer=pacer,
            transport=httpx.MockTransport(handler),
            clock=clock,
            sleep=clock.sleep,
        )
    )


def test_two_threads_reserving_at_once_get_slots_one_interval_apart(clock: FakeClock) -> None:
    # The first thread to look up the bucket's next slot holds on until the other looks too, or
    # 0.3 s pass: with the lock the second thread cannot look, so the wait times out.
    other_looked = threading.Event()
    lookups: list[int] = []
    lookup_lock = threading.Lock()

    class HeldSlots(dict[Endpoint, float]):
        def get(self, key: Endpoint, default: float | None = None) -> float | None:  # type: ignore[override]
            found = super().get(key, default)
            with lookup_lock:
                lookups.append(1)
                first = len(lookups) == 1
            if first:
                other_looked.wait(timeout=0.3)
            else:
                other_looked.set()
            return found

    sleeps: list[float] = []
    pacer = Pacer(clock=clock, sleep=sleeps.append)
    pacer._next_free = HeldSlots()
    start = threading.Barrier(2, timeout=5)

    def call() -> None:
        start.wait()
        pacer.acquire(Endpoint.GALLERY, keyed=False)

    threads = [threading.Thread(target=call) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    assert sleeps == [GALLERY_GAP]


def test_search_and_gallery_are_separate_buckets_and_cdn_shares_gallerys(
    clock: FakeClock,
) -> None:
    pacer = Pacer(clock=clock, sleep=clock.sleep)
    pacer.acquire(Endpoint.GALLERY, keyed=False)
    pacer.acquire(Endpoint.SEARCH, keyed=False)
    assert clock.sleeps == []
    pacer.acquire(Endpoint.CDN, keyed=False)
    assert clock.sleeps == [GALLERY_GAP]
    pacer.acquire(Endpoint.SEARCH, keyed=False)
    assert clock.sleeps == [GALLERY_GAP, SEARCH_GAP - GALLERY_GAP]


@pytest.mark.parametrize(
    ("headers", "wait"),
    [({"Retry-After": "40"}, 40.0), ({"Retry-After": "100000"}, 300.0), ({}, 15.0)],
    ids=["retry-after", "capped-at-300", "default"],
)
def test_a_429_seen_by_one_client_holds_every_client_of_the_pacer(
    stack: ExitStack, headers: dict[str, str], wait: float
) -> None:
    # The clock stands still, so the cooldown A caused is still running when B asks.
    still = FakeClock()
    sleeps: list[float] = []
    pacer = Pacer(clock=still, sleep=sleeps.append)
    limited = Answers(httpx.Response(429, headers=headers, json={}), json_response({}))
    other = Answers(json_response({}))
    a = NhentaiClient(
        pacer=pacer, transport=httpx.MockTransport(limited), clock=still, sleep=sleeps.append
    )
    b = NhentaiClient(
        pacer=pacer, transport=httpx.MockTransport(other), clock=still, sleep=sleeps.append
    )
    stack.enter_context(a)
    stack.enter_context(b)
    a.get_json(Endpoint.GALLERY, "galleries/1")
    assert sleeps == [wait]
    b.get_json(Endpoint.SEARCH, "search")
    assert sleeps == [wait, wait]
    assert other.paths == ["search"]


def test_a_cooldown_never_shortens_a_longer_one(clock: FakeClock) -> None:
    pacer = Pacer(clock=clock, sleep=clock.sleep)
    pacer.cool_down(60)
    pacer.cool_down(10)
    assert pacer.cooldown_until == clock.now + 60


def test_a_wait_over_max_wait_is_refused_and_reserves_no_slot(clock: FakeClock) -> None:
    pacer = Pacer(clock=clock, sleep=clock.sleep)
    pacer.acquire(Endpoint.GALLERY, keyed=False)
    with pytest.raises(PacingWaitError) as refused:
        pacer.acquire(Endpoint.GALLERY, keyed=False, max_wait=1.0)
    assert refused.value.retry_after == GALLERY_GAP
    pacer.acquire(Endpoint.GALLERY, keyed=False, max_wait=GALLERY_GAP)
    assert clock.sleeps == [GALLERY_GAP]


def test_a_block_stops_every_request_for_30_minutes_without_asking(
    clock: FakeClock, stack: ExitStack
) -> None:
    pacer = Pacer(clock=clock, sleep=clock.sleep)
    blocked = Answers(httpx.Response(403, text="<html>Just a moment...</html>"), json_response({}))
    a = client(stack, pacer, blocked, clock)
    other = Answers(json_response({}))
    b = client(stack, pacer, other, clock)
    with pytest.raises(BlockedError, match="blocked by nhentai's protection"):
        a.get_json(Endpoint.GALLERY, "galleries/1")
    assert BLOCKED_SECONDS == 30 * 60
    clock.now += BLOCKED_SECONDS - 1
    with pytest.raises(BlockedError, match="requests paused for 1s"):
        b.get_json(Endpoint.SEARCH, "search")
    assert other.paths == []
    clock.now += 1
    b.get_json(Endpoint.SEARCH, "search")
    assert other.paths == ["search"]


@pytest.mark.parametrize(
    ("state", "gap"),
    [
        (KeyState.UNVERIFIED, GALLERY_GAP),
        (KeyState.REJECTED, GALLERY_GAP),
        (KeyState.NONE, GALLERY_GAP),
        (KeyState.VALID, KEYED_GALLERY_GAP),
    ],
)
def test_a_key_gets_the_keyed_rate_only_once_it_is_valid(
    clock: FakeClock, stack: ExitStack, state: KeyState, gap: float
) -> None:
    pacer = Pacer(clock=clock, sleep=clock.sleep)
    pacer.key_state = state
    keyed = client(stack, pacer, Answers(json_response({})), clock, key=API_KEY)
    keyed.get_json(Endpoint.GALLERY, "galleries/1")
    keyed.get_json(Endpoint.GALLERY, "galleries/2")
    assert clock.sleeps == [pytest.approx(gap)]


def test_a_valid_state_without_a_key_still_paces_anonymously(
    clock: FakeClock, stack: ExitStack
) -> None:
    pacer = Pacer(clock=clock, sleep=clock.sleep)
    pacer.key_state = KeyState.VALID
    anonymous = client(stack, pacer, Answers(json_response({})), clock)
    anonymous.get_json(Endpoint.GALLERY, "galleries/1")
    anonymous.get_json(Endpoint.GALLERY, "galleries/2")
    assert clock.sleeps == [GALLERY_GAP]


@pytest.mark.parametrize(
    ("answer", "state"),
    [
        (json_response({"id": 1}), KeyState.VALID),
        (json_response({"detail": "Invalid API key"}, 401), KeyState.REJECTED),
        (json_response({"detail": "Forbidden"}, 403), KeyState.REJECTED),
        (httpx.Response(403, text="<html>Just a moment...</html>"), KeyState.UNVERIFIED),
        (json_response({"detail": "down"}, 503), KeyState.UNVERIFIED),
        (json_response({"detail": "slow down"}, 429), KeyState.UNVERIFIED),
        (httpx.ConnectError("no route"), KeyState.UNVERIFIED),
    ],
    ids=["200", "json-401", "json-403", "html-403", "503", "429", "transport"],
)
def test_the_key_check_reads_get_user_into_a_state(
    clock: FakeClock, stack: ExitStack, answer: httpx.Response | Exception, state: KeyState
) -> None:
    pacer = Pacer(clock=clock, sleep=clock.sleep)
    handler = Answers(answer)
    keyed = client(stack, pacer, handler, clock, key=API_KEY)
    assert keyed.check_key() is state
    assert pacer.key_state is state
    assert handler.paths == ["user"]


def test_without_a_key_the_check_asks_nothing(clock: FakeClock, stack: ExitStack) -> None:
    pacer = Pacer(clock=clock, sleep=clock.sleep)
    handler = Answers(json_response({"id": 1}))
    assert client(stack, pacer, handler, clock).check_key() is KeyState.NONE
    assert handler.paths == []


def test_a_key_check_that_would_wait_too_long_is_unverified_without_a_request(
    clock: FakeClock, stack: ExitStack
) -> None:
    pacer = Pacer(clock=clock, sleep=clock.sleep)
    pacer.cool_down(120)
    handler = Answers(json_response({"id": 1}))
    keyed = client(stack, pacer, handler, clock, key=API_KEY)
    assert keyed.check_key(max_wait=10) is KeyState.UNVERIFIED
    assert handler.paths == [] and clock.sleeps == []
    assert keyed.check_key() is KeyState.VALID
    assert clock.sleeps == [120.0]


def test_a_json_401_during_a_run_marks_the_key_rejected(clock: FakeClock, stack: ExitStack) -> None:
    pacer = Pacer(clock=clock, sleep=clock.sleep)
    pacer.key_state = KeyState.VALID
    handler = Answers(json_response({"detail": "Invalid API key"}, 401))
    keyed = client(stack, pacer, handler, clock, key=API_KEY)
    with pytest.raises(ApiKeyError):
        keyed.get_json(Endpoint.GALLERY, "galleries/1")
    assert pacer.key_state is KeyState.REJECTED


@pytest.mark.parametrize(
    ("headers", "message"),
    [
        ([{"Retry-After": "1"}, {"Retry-After": "2"}, {"Retry-After": "3"}, {}], "backing off 6s"),
        ([{}, {}, {}, {}], "backing off 105s"),
    ],
    ids=["retry-after", "default"],
)
def test_the_rate_limit_error_says_how_long_it_really_backed_off(
    clock: FakeClock, stack: ExitStack, headers: list[dict[str, str]], message: str
) -> None:
    pacer = Pacer(clock=clock, sleep=clock.sleep)
    answers = Answers(*(httpx.Response(429, headers=h, json={}) for h in headers))
    with pytest.raises(RateLimitedError, match=message):
        client(stack, pacer, answers, clock).get_json(Endpoint.GALLERY, "galleries/1")
    assert answers.paths == ["galleries/1"] * 4
