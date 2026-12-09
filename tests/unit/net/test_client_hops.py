# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The polite client follows redirects by hand, over the fake transport.

A hop is resolved against the URL that drew it, passes every gate, keeps
what a hop may keep, and is recorded. The fake's log shows what each hop
sent, so a test reads there that a credential or a body never went to
another origin.
"""

from collections.abc import Callable
from dataclasses import replace

import pytest

from fault.harness import (
    GROUP,
    Read,
    Rig,
    Spec,
    Wire,
    expect,
    fetch,
    get,
    open_fake,
    run_scenario,
    table,
)
from fault.scenarios import (
    Origin,
    OriginUrl,
    Reply,
    Route,
    Scenario,
    Step,
    redirect,
    retry_after,
)
from provsnap._core.errors import InternalError, ProvsnapError
from provsnap._net.errors import (
    CeilingExceededError,
    CircuitOpenError,
    ProtocolError,
    RedirectRefusedError,
    RetryAfterTooLongError,
    TooManyRedirectsError,
    UrlNotAllowedError,
)
from provsnap._net.events import AttemptEvent, HopEvent, WaitEvent, WaitReason
from provsnap._net.policy import HostKind, Numbers
from provsnap._ports import Credential, Method, Request, ResponseClass

pytestmark = pytest.mark.anyio

NUMBERS = Numbers()
INTERVAL = 1 / 4.0
CANARY = "canary-secret"
KEY = "X-Api-Key"
BOTH = Spec(("main", "other"))
"""One group of API hosts that holds both origins."""


def _scenario(*routes: Route) -> Scenario:
    return Scenario(origins=(Origin("main"), Origin("other")), routes=routes)


def _route(path: str, *steps: Step, method: str = "GET", origin: str = "main") -> Route:
    return Route(origin, method, path, steps)


def _to(status: int, target: str, *, origin: str = "main") -> Reply:
    return redirect(status, OriginUrl(origin, target))


def _seen(wire: Wire) -> list[tuple[str, str, str, float]]:
    return [
        (arrival.origin, arrival.method, arrival.target, arrival.time)
        for arrival in wire.peer.arrivals
    ]


async def _send(  # noqa: PLR0913 - what a test may set, each a keyword
    scenario: Scenario,
    request: Callable[[Wire], Request],
    *,
    spec: Spec = BOTH,
    rig: Rig | None = None,
    raises: Callable[[Wire], tuple[type[ProvsnapError], str]] | None = None,
    origins: tuple[str, ...] | None = None,
    ceilings: dict[str, int] | None = None,
    specs: tuple[Spec, ...] = (),
) -> tuple[Read | ProvsnapError, Wire, Rig]:
    # Sends one request and returns what it read, or the error that `raises`
    # names exactly, with its whole message.
    chosen = rig or Rig()
    outcome: list[Read | ProvsnapError] = []
    policies = table(spec, *specs)
    async with (
        open_fake(scenario, policies=policies, clock=chosen.clock) as wire,
        chosen.client(wire, origins=origins, ceilings=ceilings) as client,
    ):

        async def work() -> None:
            if raises is None:
                outcome.append(await fetch(client, request(wire)))
                return
            error, message = raises(wire)
            outcome.append(
                await expect(error, message, lambda: fetch(client, request(wire)))
            )

        await run_scenario(chosen.clock, work)
    (result,) = outcome
    return result, wire, chosen


def _a(wire: Wire) -> Request:
    return get(wire.url("main", "/a"))


# A hop is followed through every gate, and recorded.


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_a_redirect_is_followed_by_hand(status: int) -> None:
    """The hop is admitted like any request, and its response is the one returned."""
    scenario = _scenario(
        _route("/a", _to(status, "/b")), _route("/b", Reply(200, body=b"done"))
    )
    result, wire, rig = await _send(scenario, _a)
    assert isinstance(result, Read)
    assert (result.status, result.body, result.attempts) == (200, b"done", 1)
    assert _seen(wire) == [
        ("main", "GET", "/a", 0.0),
        ("main", "GET", "/b", INTERVAL),
    ]
    (attempt,) = rig.sink.of_kind(AttemptEvent)
    (hop,) = rig.sink.of_kind(HopEvent)
    assert (attempt.target, attempt.status, attempt.monotonic) == ("/a", status, 0.0)
    assert (hop.target, hop.status, hop.hop, hop.attempt, hop.monotonic) == (
        "/b",
        200,
        1,
        1,
        INTERVAL,
    )
    assert hop.body_bytes == len(b"done")


@pytest.mark.parametrize("location", ["/b", "b", "./b", "../b"])
async def test_a_relative_location_is_resolved_against_the_url_that_drew_it(
    location: str,
) -> None:
    """Resolved by the URL parser, as RFC 3986 resolves a reference."""
    scenario = _scenario(
        _route("/a", redirect(302, location)), _route("/b", Reply(200))
    )
    result, wire, _ = await _send(scenario, _a)
    assert isinstance(result, Read)
    assert [arrival.target for arrival in wire.peer.arrivals] == ["/a", "/b"]


@pytest.mark.parametrize("status", [300, 304, 305])
async def test_another_redirection_status_is_returned(status: int) -> None:
    """Only 301, 302, 303, 307, and 308 are hops."""
    reply = Reply(status) if status == 304 else _to(status, "/b")
    result, wire, _ = await _send(_scenario(_route("/a", reply)), _a)
    assert isinstance(result, Read)
    assert result.status == status
    assert len(wire.peer.arrivals) == 1


async def test_a_redirect_with_no_location_is_returned() -> None:
    """A 302 with nothing to follow goes to the caller as a response."""
    result, wire, _ = await _send(_scenario(_route("/a", Reply(302))), _a)
    assert isinstance(result, Read)
    assert result.status == 302
    assert len(wire.peer.arrivals) == 1


# What a hop keeps.


def _post(
    wire: Wire, *, credential: bool = True, body: bytes | None = b"cid=2244"
) -> Request:
    return get(
        wire.url("main", "/a"),
        method=Method.POST,
        headers=(
            ("Content-Type", "application/x-www-form-urlencoded"),
            ("Accept", "*/*"),
        ),
        body=body,
        reads_only=True,
        credential=Credential(wire.origins["main"], KEY, CANARY)
        if credential
        else None,
    )


@pytest.mark.parametrize("origin", ["main", "other"])
async def test_a_303_turns_a_post_into_a_get_without_its_body(origin: str) -> None:
    """The body and its type go, and the credential goes only to its own origin."""
    scenario = _scenario(
        _route("/a", _to(303, "/b", origin=origin), method="POST"),
        _route("/b", Reply(200), origin=origin),
    )
    result, wire, _ = await _send(scenario, _post)
    assert isinstance(result, Read)
    _, hop = wire.peer.arrivals
    assert (hop.origin, hop.method, hop.body) == (origin, "GET", b"")
    assert hop.header("Content-Type") is None
    assert hop.header("Content-Length") is None
    assert hop.header("Accept") == "*/*"
    assert hop.header(KEY) == (CANARY if origin == "main" else None)


async def test_a_303_keeps_a_head_a_head() -> None:
    """A HEAD asks for no body, and neither does the request that follows it."""
    scenario = _scenario(
        _route("/a", _to(303, "/b"), method="HEAD"),
        _route("/b", Reply(200), method="HEAD"),
    )
    result, wire, _ = await _send(
        scenario, lambda wire: get(wire.url("main", "/a"), method=Method.HEAD)
    )
    assert isinstance(result, Read)
    assert [arrival.method for arrival in wire.peer.arrivals] == ["HEAD", "HEAD"]


@pytest.mark.parametrize("status", [301, 302])
async def test_a_301_or_302_in_answer_to_a_post_is_refused(status: int) -> None:
    """Following it as a GET would drop the query that the POST's body holds."""
    scenario = _scenario(
        _route("/a", _to(status, "/b"), method="POST"), _route("/b", Reply(200))
    )
    result, wire, _ = await _send(
        scenario,
        _post,
        raises=lambda wire: (
            RedirectRefusedError,
            (
                f'the redirect to "{wire.url("main", "/b")}" is refused: it would'
                " turn a POST into a GET"
            ),
        ),
    )
    assert isinstance(result, RedirectRefusedError)
    assert result.attempts_used == 1
    assert len(wire.peer.arrivals) == 1


@pytest.mark.parametrize("status", [307, 308])
async def test_a_307_or_308_resends_the_body_to_the_same_origin(status: int) -> None:
    """The method, the body, its type, and the credential all go to the hop."""
    scenario = _scenario(
        _route("/a", _to(status, "/b"), method="POST"),
        _route("/b", Reply(200), method="POST"),
    )
    result, wire, _ = await _send(scenario, _post)
    assert isinstance(result, Read)
    first, hop = wire.peer.arrivals
    assert (hop.method, hop.body) == ("POST", b"cid=2244")
    assert hop.header("Content-Type") == "application/x-www-form-urlencoded"
    assert hop.header(KEY) == CANARY
    assert first.header_set() == hop.header_set()


@pytest.mark.parametrize("status", [307, 308])
async def test_a_hop_that_would_carry_a_body_to_another_origin_is_refused(
    status: int,
) -> None:
    """Nothing reaches the other origin."""
    scenario = _scenario(_route("/a", _to(status, "/b", origin="other"), method="POST"))
    result, wire, _ = await _send(
        scenario,
        _post,
        raises=lambda wire: (
            RedirectRefusedError,
            (
                f'the redirect to "{wire.url("other", "/b")}" is refused: it would'
                " carry the request's body to another origin"
            ),
        ),
    )
    assert isinstance(result, RedirectRefusedError)
    assert [arrival.origin for arrival in wire.peer.arrivals] == ["main"]


async def test_a_post_with_no_body_may_hop_to_another_origin_alone() -> None:
    """There is no body to carry, and the credential stays with its origin."""
    scenario = _scenario(
        _route("/a", _to(307, "/b", origin="other"), method="POST"),
        _route("/b", Reply(200), method="POST", origin="other"),
    )
    result, wire, _ = await _send(scenario, lambda wire: _post(wire, body=None))
    assert isinstance(result, Read)
    _, hop = wire.peer.arrivals
    assert (hop.origin, hop.method, hop.body) == ("other", "POST", b"")
    assert hop.header(KEY) is None
    assert hop.header("Content-Type") is None


@pytest.mark.parametrize("origin", ["main", "other"])
async def test_a_hop_keeps_the_callers_accept_and_range(origin: str) -> None:
    """And the credential only on its own origin."""
    headers = (
        ("Accept", "application/gzip"),
        ("Range", "bytes=10-"),
        ("If-Range", '"v1"'),
    )
    scenario = _scenario(
        _route("/a", _to(302, "/b", origin=origin)),
        _route("/b", Reply(206, body=b"tail"), origin=origin),
    )
    result, wire, rig = await _send(
        scenario,
        lambda wire: get(
            wire.url("main", "/a"),
            response_class=ResponseClass.FILE,
            headers=headers,
            credential=Credential(wire.origins["main"], KEY, CANARY),
            deadline=60.0,
        ),
    )
    assert isinstance(result, Read)
    _, hop = wire.peer.arrivals
    for name, value in headers:
        assert hop.header(name) == value
    assert hop.header("Accept-Encoding") == "identity"
    assert hop.header(KEY) == (CANARY if origin == "main" else None)
    (event,) = rig.sink.of_kind(HopEvent)
    assert event.byte_range == "bytes=10-"


@pytest.mark.parametrize("origin", ["main", "other"])
async def test_a_hop_drops_the_callers_if_none_match(origin: str) -> None:
    """The ETag was the request's own URL's, so the hop asks for the file whole.

    A 304 can then answer only the URL that the ETag was sent to.
    """
    etag = '"v1"'
    headers = (("Accept", "application/gzip"), ("If-None-Match", etag))
    scenario = _scenario(
        _route("/a", _to(302, "/b", origin=origin)),
        _route("/b", Reply(200, body=b"whole"), origin=origin),
    )
    result, wire, _ = await _send(
        scenario,
        lambda wire: get(
            wire.url("main", "/a"),
            response_class=ResponseClass.FILE,
            headers=headers,
            deadline=60.0,
        ),
    )
    assert isinstance(result, Read)
    assert (result.status, result.body) == (200, b"whole")
    first, hop = wire.peer.arrivals
    assert first.header("If-None-Match") == etag
    assert hop.header("If-None-Match") is None
    assert hop.header("Accept") == "application/gzip"


# Hops that are refused before a connection.


@pytest.mark.parametrize(
    ("location", "shown", "reason"),
    [
        (
            OriginUrl("main", "/b", scheme="http"),
            lambda wire: wire.url("main", "/b").replace("https:", "http:", 1),
            "its scheme is not https",
        ),
        (
            "https://evil.example/b?token=canary",
            lambda _wire: "https://evil.example/b?token=REDACTED",
            "its origin is not one that this client may reach",
        ),
        (
            OriginUrl("other", "/b"),
            lambda wire: wire.url("other", "/b"),
            "its origin is not one that this client may reach",
        ),
        (
            "https://user:canary@localhost/b",
            lambda _wire: "https://localhost/b",
            "it holds user-info",
        ),
    ],
)
async def test_a_hop_that_breaks_the_url_rules_is_refused(
    location: str | OriginUrl, shown: Callable[[Wire], str], reason: str
) -> None:
    """It names the hop in redacted form, and nothing is sent to it."""
    scenario = _scenario(_route("/a", redirect(302, location)))
    result, wire, _ = await _send(
        scenario,
        _a,
        origins=("main",),
        raises=lambda wire: (
            RedirectRefusedError,
            f'the redirect to "{shown(wire)}" is refused: {reason}',
        ),
    )
    assert isinstance(result, RedirectRefusedError)
    assert result.attempts_used == 1
    assert [arrival.origin for arrival in wire.peer.arrivals] == ["main"]


# A request that names its origins: an adapter's, through its context.


def _held(wire: Wire, target: str, *names: str) -> Request:
    # A GET on `main` that names the origins it may reach.
    return replace(
        get(wire.url("main", target)),
        origins=frozenset(wire.origins[name] for name in names),
    )


async def test_a_hop_to_an_origin_that_the_request_does_not_name_is_refused() -> None:
    """The client may reach it, but the request may not: nothing is sent to it."""
    scenario = _scenario(
        _route("/a", _to(302, "/b", origin="other")),
        _route("/b", Reply(200, body=b"canary"), origin="other"),
    )
    result, wire, _ = await _send(
        scenario,
        lambda wire: _held(wire, "/a", "main"),
        raises=lambda wire: (
            RedirectRefusedError,
            (
                f'the redirect to "{wire.url("other", "/b")}" is refused: its'
                " origin is not one that this request may reach"
            ),
        ),
    )
    assert isinstance(result, RedirectRefusedError)
    assert result.attempts_used == 1
    assert [arrival.origin for arrival in wire.peer.arrivals] == ["main"]


async def test_a_hop_to_an_origin_that_the_request_names_is_followed() -> None:
    """Each origin that it names is reached, as on a plain request."""
    scenario = _scenario(
        _route("/a", _to(302, "/b")),
        _route("/b", _to(307, "/c", origin="other")),
        _route("/c", Reply(200, body=b"done"), origin="other"),
    )
    result, wire, _ = await _send(
        scenario, lambda wire: _held(wire, "/a", "main", "other")
    )
    assert isinstance(result, Read)
    assert (result.status, result.body) == (200, b"done")
    assert [arrival.origin for arrival in wire.peer.arrivals] == [
        "main",
        "main",
        "other",
    ]


async def test_a_retry_holds_its_hops_to_the_request_s_origins() -> None:
    """Each attempt starts again at the request's URL, under the same origins."""
    scenario = _scenario(
        _route("/a", Reply(503), _to(302, "/b", origin="other")),
        _route("/b", Reply(200), origin="other"),
    )
    result, wire, _ = await _send(
        scenario,
        lambda wire: _held(wire, "/a", "main"),
        raises=lambda wire: (
            RedirectRefusedError,
            (
                f'the redirect to "{wire.url("other", "/b")}" is refused: its'
                " origin is not one that this request may reach"
            ),
        ),
    )
    assert isinstance(result, RedirectRefusedError)
    assert result.attempts_used == 2
    assert [arrival.origin for arrival in wire.peer.arrivals] == ["main", "main"]


async def test_a_first_url_outside_the_request_s_origins_is_not_allowed() -> None:
    """It is refused before it is sent, as a hop to it would be."""
    scenario = _scenario(_route("/a", Reply(200), origin="other"))
    result, wire, _ = await _send(
        scenario,
        lambda wire: replace(
            get(wire.url("other", "/a")),
            origins=frozenset({wire.origins["main"]}),
        ),
        raises=lambda wire: (
            UrlNotAllowedError,
            (
                f'the URL "{wire.url("other", "/a")}" is not allowed: its origin is'
                " not one that this request may reach"
            ),
        ),
    )
    assert isinstance(result, UrlNotAllowedError)
    assert result.attempts_used == 0
    assert wire.peer.arrivals == ()


async def test_a_request_that_names_an_origin_beyond_its_client_s_is_misuse() -> None:
    """A request's origins narrow the client's, and never widen them."""
    scenario = _scenario(_route("/a", Reply(200)))
    result, wire, _ = await _send(
        scenario,
        lambda wire: _held(wire, "/a", "main", "other"),
        origins=("main",),
        raises=lambda _wire: (
            InternalError,
            "a request may reach only origins that its client is bound to",
        ),
    )
    assert isinstance(result, InternalError)
    assert wire.peer.arrivals == ()


async def test_a_hop_to_a_directory_of_a_host_of_named_files_is_refused() -> None:
    """The rule for such hosts binds every hop too."""
    files = Spec(("main",), kind=HostKind.FILE, named_files_only=True)
    scenario = _scenario(_route("/a.gz", _to(302, "/pub/")))
    result, wire, _ = await _send(
        scenario,
        lambda wire: get(
            wire.url("main", "/a.gz"), response_class=ResponseClass.FILE, deadline=60.0
        ),
        spec=files,
        raises=lambda wire: (
            RedirectRefusedError,
            (
                f'the redirect to "{wire.url("main", "/pub/")}" is refused: it asks'
                " a host that serves named files only for a directory"
            ),
        ),
    )
    assert isinstance(result, RedirectRefusedError)
    assert len(wire.peer.arrivals) == 1


_TWO_LOCATIONS = Reply(
    302,
    headers=(
        ("Location", OriginUrl("main", "/b")),
        ("Location", OriginUrl("main", "/c")),
    ),
)
"""A redirect that states two locations: a malformed response."""


def _malformed(wire: Wire) -> tuple[type[ProvsnapError], str]:
    return (
        ProtocolError,
        (
            f'the redirect from "{wire.url("main", "/a")}" is malformed: it states'
            " more than one Location"
        ),
    )


@pytest.mark.parametrize("max_hops", [NUMBERS.max_hops, 0])
async def test_a_redirect_that_states_two_locations_is_malformed(max_hops: int) -> None:
    """Neither is followed, nothing is retried, and the cap is not what fails it."""
    result, wire, rig = await _send(
        _scenario(_route("/a", _TWO_LOCATIONS)),
        _a,
        spec=Spec(("main", "other"), numbers=Numbers(max_hops=max_hops)),
        raises=_malformed,
    )
    assert isinstance(result, ProtocolError)
    assert result.attempts_used == 1
    assert len(wire.peer.arrivals) == 1
    (attempt,) = rig.sink.of_kind(AttemptEvent)
    assert (attempt.status, attempt.error) == (302, "net.protocol_error")
    assert rig.sink.of_kind(HopEvent) == ()


async def test_a_malformed_redirect_counts_toward_the_breaker() -> None:
    """At a threshold of one, the next request is refused, naming its code."""
    rig = Rig()
    scenario = _scenario(_route("/a", _TWO_LOCATIONS))
    spec = Spec(("main", "other"), numbers=Numbers(breaker_threshold=1))
    async with (
        open_fake(scenario, policies=table(spec), clock=rig.clock) as wire,
        rig.client(wire) as client,
    ):

        async def work() -> None:
            error, message = _malformed(wire)
            await expect(error, message, lambda: fetch(client, _a(wire)))
            refused = await expect(
                CircuitOpenError,
                f'the request to "{wire.url("main", "/a")}" was not sent: the'
                f" circuit breaker of the limit group {GROUP} opened after 1"
                " consecutive failed attempts, the last of which failed with"
                " net.protocol_error",
                lambda: fetch(client, _a(wire)),
            )
            assert refused.opened_by == "net.protocol_error"

        await run_scenario(rig.clock, work)
    assert len(wire.peer.arrivals) == 1


# The hop cap and the ceiling.


@pytest.mark.parametrize("location", [OriginUrl("main", "/b"), "", "#top"])
async def test_a_redirect_loop_stops_at_the_hop_cap(location: str | OriginUrl) -> None:
    """Each hop up to the cap is sent and recorded, and one more fails."""
    numbers = Numbers(max_hops=2)
    back = OriginUrl("main", "/a") if isinstance(location, OriginUrl) else location
    scenario = _scenario(
        _route("/a", redirect(302, location)), _route("/b", redirect(302, back))
    )
    result, wire, rig = await _send(
        scenario,
        _a,
        spec=Spec(("main", "other"), numbers=numbers),
        raises=lambda wire: (
            TooManyRedirectsError,
            (
                f'the request to "{wire.url("main", "/a")}" was redirected more than 2'
                " times"
            ),
        ),
    )
    assert isinstance(result, TooManyRedirectsError)
    assert result.attempts_used == 1
    assert len(wire.peer.arrivals) == 3
    assert [event.hop for event in rig.sink.of_kind(HopEvent)] == [1, 2]
    times = [arrival.time for arrival in wire.peer.arrivals]
    assert times == [0.0, INTERVAL, 2 * INTERVAL]


async def test_every_hop_counts_toward_the_ceiling() -> None:
    """With a ceiling of two, the second hop is not sent."""
    scenario = _scenario(_route("/a", _to(302, "/b")), _route("/b", _to(302, "/c")))
    result, wire, _ = await _send(
        scenario,
        _a,
        ceilings={"main": 2},
        raises=lambda wire: (
            CeilingExceededError,
            (
                f'the request to "{wire.url("main", "/c")}" was not sent: it would pass'
                f" the ceiling of 2 requests to {wire.origins['main']}"
            ),
        ),
    )
    assert isinstance(result, CeilingExceededError)
    assert result.attempts_used == 1
    assert len(wire.peer.arrivals) == 2


# Pauses and retries across hops.


async def test_a_redirect_that_states_a_wait_holds_its_hop_in_its_group() -> None:
    """The hop is not sent before the pause ends."""
    reply = redirect(302, OriginUrl("main", "/b"), headers=(retry_after(20),))
    scenario = _scenario(_route("/a", reply), _route("/b", Reply(200)))
    result, wire, _ = await _send(scenario, _a)
    assert isinstance(result, Read)
    assert [arrival.time for arrival in wire.peer.arrivals] == [0.0, 20.0]


async def test_a_redirect_that_states_a_wait_holds_its_hop_in_another_group() -> None:
    """The hop waits out the pause of the group that redirected it."""
    reply = redirect(302, OriginUrl("other", "/b"), headers=(retry_after(20),))
    scenario = _scenario(_route("/a", reply), _route("/b", Reply(200), origin="other"))
    result, wire, rig = await _send(
        scenario, _a, spec=Spec(("main",)), specs=(Spec(("other",), name="second"),)
    )
    assert isinstance(result, Read)
    assert _seen(wire) == [("main", "GET", "/a", 0.0), ("other", "GET", "/b", 20.0)]
    (wait,) = rig.sink.of_kind(WaitEvent)
    assert (wait.reason, wait.group, wait.seconds, wait.target) == (
        WaitReason.PAUSE,
        GROUP,
        20.0,
        "/b",
    )


async def test_a_redirect_that_states_too_long_a_wait_fails_its_request() -> None:
    """Its hop is never sent."""
    too_long = int(NUMBERS.retry_after_max) + 1
    reply = redirect(302, OriginUrl("main", "/b"), headers=(retry_after(too_long),))
    result, wire, _ = await _send(
        _scenario(_route("/a", reply)),
        _a,
        raises=lambda wire: (
            RetryAfterTooLongError,
            (
                f'the request to "{wire.url("main", "/a")}" was answered with status'
                " 302 and asked by Retry-After to wait more than"
                f" {NUMBERS.retry_after_max:g} s, which is never waited out"
            ),
        ),
    )
    assert isinstance(result, RetryAfterTooLongError)
    assert len(wire.peer.arrivals) == 1


async def test_a_retry_starts_again_at_the_requests_own_url() -> None:
    """A hop answered with 503 is retried from the first URL, its hops renumbered."""
    scenario = _scenario(
        _route("/a", _to(302, "/b")), _route("/b", Reply(503), Reply(200))
    )
    result, wire, rig = await _send(scenario, _a)
    assert isinstance(result, Read)
    assert (result.status, result.attempts) == (200, 2)
    end = INTERVAL + NUMBERS.pause_after_503
    halved = 1 / (4.0 * NUMBERS.rate_after_pause)
    assert _seen(wire) == [
        ("main", "GET", "/a", 0.0),
        ("main", "GET", "/b", INTERVAL),
        ("main", "GET", "/a", end),
        ("main", "GET", "/b", end + halved),
    ]
    assert [(event.attempt, event.hop) for event in rig.sink.of_kind(HopEvent)] == [
        (1, 1),
        (2, 1),
    ]
    assert [event.attempt for event in rig.sink.of_kind(AttemptEvent)] == [1, 2]


async def test_a_hops_target_is_redacted_in_its_event() -> None:
    """A canary in the hop's query appears in no event."""
    scenario = _scenario(
        _route("/a", _to(302, "/b?token=canary")),
        _route("/b?token=canary", Reply(200)),
    )
    result, _, rig = await _send(scenario, _a)
    assert isinstance(result, Read)
    (hop,) = rig.sink.of_kind(HopEvent)
    assert hop.target == "/b?token=REDACTED"
    assert all("canary" not in event.model_dump_json() for event in rig.sink.events)
