# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the scenarios of the fault server, `fault.scenarios`.

`answer` is the one reading of a scripted step that the server and the fake
transport both follow, so these tests pin what each step sends: the head,
the framing, the bytes, and what becomes of the connection. They open no
socket.
"""

import gzip
import zlib
from datetime import UTC, datetime, timedelta

import pytest

from fault.scenarios import (
    UNSCRIPTED,
    Answer,
    DateAfter,
    Drop,
    End,
    File,
    Framing,
    Incoming,
    OnConnect,
    Origin,
    OriginUrl,
    Phase,
    Proxy,
    RangeMode,
    Raw,
    Reply,
    Route,
    Scenario,
    ScenarioState,
    Stall,
    Throttle,
    Trickle,
    answer,
    gzip_bomb,
    gzip_member,
    gzip_members,
    gzip_trailed,
    gzip_truncated,
    html_page,
    http_date,
    redirect,
    render,
    retry_after,
    seeded_bytes,
    set_cookie,
    strong_etag,
    throttling,
    weak_etag,
)

NOW = datetime(2026, 1, 1, tzinfo=UTC)
PORTS = {"main": 1001, "other": 1002}
CONTENT = b"0123456789"


def _in(
    method: str = "GET", target: str = "/x", headers: tuple[tuple[str, str], ...] = ()
) -> Incoming:
    return Incoming(method, target, headers)


def _answer(step: Reply | File | Trickle, incoming: Incoming | None = None) -> Answer:
    plan = answer(step, incoming or _in(), PORTS, NOW)
    assert isinstance(plan, Answer)
    return plan


# Replies


def test_a_reply_declares_its_length_and_keeps_the_connection() -> None:
    """With nothing else said, the whole body follows a `Content-Length`."""
    plan = _answer(Reply(200, headers=(("X-A", "1"),), body=b"hello"))
    assert plan == Answer(
        status=200,
        reason="OK",
        headers=(("X-A", "1"), ("Content-Length", "5")),
        body=b"hello",
        complete=True,
        framing=Framing.LENGTH,
        end=End.KEEP,
    )


@pytest.mark.parametrize("status", [204, 304])
def test_a_reply_that_has_no_body_has_no_framing(status: int) -> None:
    """A 204 and a 304 carry neither a length nor a body."""
    plan = _answer(Reply(status))
    assert (plan.headers, plan.body, plan.framing, plan.end) == (
        (),
        b"",
        Framing.NONE,
        End.KEEP,
    )


def test_a_chunked_reply_ends_with_its_last_chunk() -> None:
    """A whole chunked body is complete, and its connection is kept."""
    plan = _answer(Reply(200, body=b"hello", framing=Framing.CHUNKED, chunk=2))
    assert plan.headers == (("Transfer-Encoding", "chunked"),)
    assert (plan.body, plan.chunk, plan.complete, plan.end) == (
        b"hello",
        2,
        True,
        End.KEEP,
    )


def test_a_body_that_ends_with_the_connection_closes_it() -> None:
    """No length is sent, and the connection is announced and then closed."""
    plan = _answer(Reply(200, body=b"hello", framing=Framing.CLOSE))
    assert plan.headers == (("Connection", "close"),)
    assert (plan.complete, plan.end) == (True, End.CLOSE)


def test_a_body_cut_short_is_incomplete_and_closes() -> None:
    """The head declares the whole body; fewer bytes follow."""
    plan = _answer(Reply(200, body=b"hello", send=3))
    assert plan.headers == (("Content-Length", "5"), ("Connection", "close"))
    assert (plan.body, plan.complete, plan.end) == (b"hel", False, End.CLOSE)


def test_a_body_longer_or_shorter_than_declared() -> None:
    """The declared length is sent as given, with every byte of the body."""
    longer = _answer(Reply(200, body=b"hello", declared_length=3))
    assert longer.headers == (("Content-Length", "3"), ("Connection", "close"))
    assert (longer.body, longer.complete, longer.end) == (b"hello", True, End.CLOSE)
    shorter = _answer(Reply(200, body=b"hello", declared_length=9))
    assert shorter.headers == (("Content-Length", "9"), ("Connection", "close"))
    assert (shorter.body, shorter.complete, shorter.end) == (b"hello", False, End.CLOSE)


def test_a_chunked_body_cut_short_never_sends_its_last_chunk() -> None:
    """Without the last chunk the body is incomplete."""
    plan = _answer(Reply(200, body=b"hello", framing=Framing.CHUNKED, send=2))
    assert (plan.body, plan.complete, plan.end) == (b"he", False, End.CLOSE)


@pytest.mark.parametrize("end", [End.CLOSE, End.HOLD])
def test_an_end_that_is_scripted_is_kept_and_announced(end: End) -> None:
    """A connection the server will not keep is announced with `Connection: close`."""
    plan = _answer(Reply(200, body=b"hello", end=end))
    assert plan.headers == (("Content-Length", "5"), ("Connection", "close"))
    assert (plan.complete, plan.end) == (True, end)


def test_a_cut_body_may_end_with_a_reset_or_keep_its_connection() -> None:
    """The client meets an error, or waits for the rest, as on the server."""
    reset = _answer(Reply(200, body=b"hello", send=3, end=End.RESET))
    assert (reset.body, reset.complete, reset.end) == (b"hel", False, End.RESET)
    kept = _answer(Reply(200, body=b"hello", send=3, end=End.KEEP))
    assert kept.headers == (("Content-Length", "5"),)
    assert (kept.body, kept.complete, kept.end) == (b"hel", False, End.KEEP)
    closed = _answer(Reply(200, body=b"hello", framing=Framing.CLOSE, end=End.RESET))
    assert (closed.body, closed.complete, closed.end) == (b"hello", True, End.RESET)


def test_a_reset_after_a_whole_file_is_refused_when_it_is_read() -> None:
    """Whether the answer is whole depends on the range, so it is checked then."""
    file = File(CONTENT, send=6, end=End.RESET)
    with pytest.raises(ValueError, match=r"^a reset after a whole response may"):
        _file_answer(file, ("Range", "bytes=4-"))
    assert not _file_answer(file).complete


def test_a_head_request_gets_the_head_alone() -> None:
    """The head declares the length a GET would get, and no byte follows."""
    plan = _answer(Reply(200, body=b"hello"), _in("HEAD"))
    assert plan.headers == (("Content-Length", "5"),)
    assert (plan.body, plan.framing, plan.complete, plan.end) == (
        b"",
        Framing.NONE,
        True,
        End.KEEP,
    )


def test_a_status_with_no_phrase_is_unknown() -> None:
    """A status past 599, which the port cannot carry, is sent all the same."""
    assert _answer(Reply(700)).reason == "Unknown"


def test_scripted_values_are_rendered_when_answering() -> None:
    """URLs on the scenario's origins, and dates after the answer."""
    reply = Reply(
        302,
        headers=(
            ("Location", OriginUrl("other", "/y?z=1")),
            ("X-Plain", OriginUrl("main", scheme="http")),
            retry_after(DateAfter(10.7)),
        ),
    )
    plan = _answer(reply)
    assert plan.headers[:3] == (
        ("Location", "https://localhost:1002/y?z=1"),
        ("X-Plain", "http://localhost:1001/"),
        ("Retry-After", "Thu, 01 Jan 2026 00:00:10 GMT"),
    )
    with pytest.raises(ValueError, match=r"^the URL names 'gone', which the scenario"):
        render(OriginUrl("gone"), PORTS, NOW)


# Files


def _file_answer(file: File, *headers: tuple[str, str], method: str = "GET") -> Answer:
    return _answer(file, _in(method, headers=headers))


def test_a_file_without_a_range_is_sent_whole_with_its_validators() -> None:
    """The ETag, the date, and `Accept-Ranges`, then any scripted header."""
    file = File(
        CONTENT,
        etag=strong_etag("v1"),
        last_modified="Wed, 31 Dec 2025 00:00:00 GMT",
        headers=(("Content-Type", "application/gzip"),),
    )
    plan = _file_answer(file)
    assert (plan.status, plan.body, plan.end) == (200, CONTENT, End.KEEP)
    assert plan.headers == (
        ("ETag", '"v1"'),
        ("Last-Modified", "Wed, 31 Dec 2025 00:00:00 GMT"),
        ("Accept-Ranges", "bytes"),
        ("Content-Type", "application/gzip"),
        ("Content-Length", "10"),
    )


@pytest.mark.parametrize(
    ("asked", "content_range", "body"),
    [
        ("bytes=4-", "bytes 4-9/10", b"456789"),
        ("bytes=2-4", "bytes 2-4/10", b"234"),
        ("bytes=8-99", "bytes 8-9/10", b"89"),
        (" bytes=9- ", "bytes 9-9/10", b"9"),
    ],
)
def test_a_range_is_honored(asked: str, content_range: str, body: bytes) -> None:
    """A 206 with the bytes asked for, and a `Content-Range` that says which."""
    plan = _file_answer(File(CONTENT, etag=strong_etag("v1")), ("Range", asked))
    assert (plan.status, plan.body, plan.complete, plan.end) == (
        206,
        body,
        True,
        End.KEEP,
    )
    assert ("Content-Range", content_range) in plan.headers
    assert ("Content-Length", str(len(body))) in plan.headers


@pytest.mark.parametrize(
    ("if_range", "status"),
    [
        ('"v1"', 206),
        ('"v2"', 200),
        ('W/"v1"', 200),
        ("Wed, 31 Dec 2025 00:00:00 GMT", 206),
        ("Thu, 01 Jan 2026 00:00:00 GMT", 200),
    ],
)
def test_if_range_turns_a_range_into_the_whole_file_unless_it_validates(
    if_range: str, status: int
) -> None:
    """A strong match or the same date keeps the range; anything else gets all."""
    file = File(CONTENT, etag='"v1"', last_modified="Wed, 31 Dec 2025 00:00:00 GMT")
    plan = _file_answer(file, ("Range", "bytes=4-"), ("If-Range", if_range))
    assert plan.status == status
    assert plan.body == (CONTENT[4:] if status == 206 else CONTENT)


def test_a_weak_etag_never_validates_a_range() -> None:
    """A file whose ETag is weak answers every `If-Range` with the whole file."""
    file = File(CONTENT, etag=weak_etag("v1"))
    plan = _file_answer(file, ("Range", "bytes=4-"), ("If-Range", 'W/"v1"'))
    assert plan.status == 200
    plan = _file_answer(file, ("Range", "bytes=4-"), ("If-Range", '"v1"'))
    assert plan.status == 200


def test_a_file_that_ignores_if_range_answers_the_range() -> None:
    """A server that does not check `If-Range` splices another version."""
    file = File(CONTENT, etag='"v2"', if_range=False)
    plan = _file_answer(file, ("Range", "bytes=4-"), ("If-Range", '"v1"'))
    assert (plan.status, plan.body) == (206, CONTENT[4:])
    assert ("ETag", '"v2"') in plan.headers


@pytest.mark.parametrize(
    ("file", "asked"),
    [
        (File(CONTENT), "bytes=10-"),
        (File(CONTENT, ranges=RangeMode.UNSATISFIABLE), "bytes=0-"),
    ],
)
def test_an_unsatisfiable_range_gets_a_416(file: File, asked: str) -> None:
    """With the length of the whole file in its `Content-Range`."""
    plan = _file_answer(file, ("Range", asked))
    assert (plan.status, plan.body) == (416, b"")
    assert ("Content-Range", "bytes */10") in plan.headers
    assert ("Content-Length", "0") in plan.headers


@pytest.mark.parametrize(
    "asked", ["bytes=0-1,4-5", "bytes=5-2", "bytes=-3", "items=0-1", "bytes=x-"]
)
def test_a_range_that_is_not_one_range_of_bytes_is_ignored(asked: str) -> None:
    """RFC 9110 lets a server ignore a range it does not support."""
    plan = _file_answer(File(CONTENT), ("Range", asked))
    assert (plan.status, plan.body) == (200, CONTENT)


def test_a_file_that_ignores_ranges_sends_it_whole() -> None:
    """A 200 to a range, which a resume must take as a restart."""
    plan = _file_answer(File(CONTENT, ranges=RangeMode.IGNORE), ("Range", "bytes=4-"))
    assert (plan.status, plan.body) == (200, CONTENT)
    assert ("Accept-Ranges", "bytes") not in plan.headers


def test_a_range_answered_with_no_bytes() -> None:
    """The head of the 206, then the connection closes before any byte."""
    plan = _file_answer(File(CONTENT, ranges=RangeMode.EMPTY), ("Range", "bytes=4-"))
    assert (plan.status, plan.body, plan.complete, plan.end) == (
        206,
        b"",
        False,
        End.CLOSE,
    )
    assert ("Content-Range", "bytes 4-9/10") in plan.headers
    assert ("Content-Length", "6") in plan.headers


def test_a_wrong_content_range_is_sent_as_scripted() -> None:
    """The bytes asked for, under a `Content-Range` that names others."""
    file = File(CONTENT, content_range="bytes 0-5/10")
    plan = _file_answer(file, ("Range", "bytes=4-"))
    assert (plan.status, plan.body) == (206, CONTENT[4:])
    assert ("Content-Range", "bytes 0-5/10") in plan.headers


def test_a_file_cut_short_and_its_head() -> None:
    """A cut applies to the 200 and to the 206 alike; a HEAD gets no body."""
    file = File(CONTENT, send=3, end=End.RESET)
    whole = _file_answer(file)
    assert (whole.body, whole.complete, whole.end) == (b"012", False, End.RESET)
    part = _file_answer(file, ("Range", "bytes=4-"))
    assert (part.status, part.body, part.complete) == (206, b"456", False)
    head = _file_answer(File(CONTENT), ("Range", "bytes=4-"), method="HEAD")
    assert (head.status, head.body, head.framing) == (200, b"", Framing.NONE)
    assert ("Content-Length", "10") in head.headers


# Trickles and the other steps


@pytest.mark.parametrize(
    ("trickle", "headers"),
    [
        (Trickle(), (("Connection", "close"),)),
        (
            Trickle(framing=Framing.LENGTH, declared_length=1000),
            (("Content-Length", "1000"), ("Connection", "close")),
        ),
        (
            Trickle(framing=Framing.CHUNKED),
            (("Transfer-Encoding", "chunked"), ("Connection", "close")),
        ),
    ],
)
def test_a_trickle_sends_its_head_and_then_bytes_without_end(
    trickle: Trickle, headers: tuple[tuple[str, str], ...]
) -> None:
    """Its body ends only at a declared length, and the connection with it."""
    plan = _answer(trickle)
    assert (plan.headers, plan.body, plan.complete, plan.end, plan.trickle) == (
        headers,
        b"",
        False,
        End.CLOSE,
        trickle.interval,
    )
    assert plan.limit == trickle.declared_length


@pytest.mark.parametrize(
    "trickle",
    [
        Trickle(),
        Trickle(framing=Framing.LENGTH, declared_length=9),
        Trickle(framing=Framing.CHUNKED),
    ],
)
def test_a_head_request_to_a_trickle_gets_the_head_alone(trickle: Trickle) -> None:
    """Its framing headers and no byte, and the connection then closes."""
    plan = _answer(trickle, _in("HEAD"))
    whole = _answer(trickle)
    assert plan.headers == whole.headers
    assert (plan.body, plan.complete, plan.framing, plan.end) == (
        b"",
        True,
        Framing.NONE,
        End.CLOSE,
    )
    assert (plan.trickle, plan.limit) == (None, None)


@pytest.mark.parametrize(
    "step", [Stall(), Stall(Phase.REQUEST_BODY), Drop(), Drop(reset=False), Raw(b"x")]
)
def test_the_steps_that_send_no_response_are_their_own_plan(
    step: Stall | Drop | Raw,
) -> None:
    """The server and the fake carry them out as they are."""
    assert answer(step, _in(), PORTS, NOW) is step


def test_an_unscripted_request_gets_a_404() -> None:
    """As text, so that no client mistakes it for a scripted answer."""
    plan = _answer(UNSCRIPTED)
    assert (plan.status, plan.body) == (404, b"unscripted request\n")


# Checks on what a scenario scripts


@pytest.mark.parametrize(
    ("make", "message"),
    [
        (lambda: Reply(99), r"^a scripted status is a final one, from 200 to 999"),
        (lambda: Reply(100), r"^a scripted status is a final one, from 200 to 999"),
        (lambda: Reply(1000), r", not 1000$"),
        (lambda: Reply(200, framing=Framing.NONE), r"^only a 204 or a 304 is framed"),
        (lambda: Reply(204, body=b"x"), r"^a 204 or a 304 carries no body and no"),
        (
            lambda: Reply(304, framing=Framing.LENGTH),
            r"^a 204 or a 304 carries no body and no framing$",
        ),
        (
            lambda: Reply(200, body=b"xx", declared_length=1, end=End.KEEP),
            r"^a body longer than it declares cannot keep its connection$",
        ),
        (
            lambda: Reply(200, body=b"x", end=End.RESET),
            (
                r"^a reset after a whole response may reach the client before the"
                r" response; cut the body short, or end with CLOSE$"
            ),
        ),
        (
            lambda: Reply(200, body=b"x", framing=Framing.CHUNKED, end=End.RESET),
            r"^a reset after a whole response",
        ),
        (lambda: Reply(204, end=End.RESET), r"^a reset after a whole response"),
        (lambda: File(b"x", end=End.RESET), r"^a reset after a whole response"),
        (lambda: Trickle(status=150), r"^a scripted status is a final one"),
        (lambda: Trickle(status=204), r"^a 204 or a 304 carries no body to trickle$"),
        (
            lambda: Trickle(framing=Framing.LENGTH, declared_length=0),
            r"^a trickle framed by a length declares at least one byte$",
        ),
        (lambda: Reply(200, headers=(("X-A", "a\r\nb"),)), r"line break or a NUL$"),
        (lambda: Reply(200, headers=(("X A:", "a"),)), r"^a scripted header name"),
        (lambda: Reply(200, send=-1), r"^a size is zero or more, not -1$"),
        (
            lambda: Reply(200, framing=Framing.CLOSE, end=End.KEEP),
            r"^a body that ends with the connection cannot keep it$",
        ),
        (lambda: File(b"x", chunk=-2), r"^a size is zero or more, not -2$"),
        (lambda: Trickle(interval=0), r"^a trickle waits a positive interval"),
        (lambda: Trickle(framing=Framing.NONE), r"^a trickle has a body$"),
        (lambda: Trickle(framing=Framing.LENGTH), r"^a trickle declares a length"),
        (lambda: Route("main", "get", "/x", (Reply(200),)), r"^a route's method"),
        (lambda: Route("main", "GET", "x", (Reply(200),)), r"^a route's target"),
        (lambda: Route("main", "GET", "/x", ()), r"^a route has at least one step$"),
        (lambda: Scenario(origins=(Origin("Main"),)), r"^a name is lowercase"),
        (
            lambda: Scenario(origins=(Origin("a"),), proxies=(Proxy("a"),)),
            r"^two origins or proxies of a scenario have the same name$",
        ),
        (
            lambda: Scenario(
                origins=(Origin("a"),), routes=(Route("b", "GET", "/", (Reply(200),)),)
            ),
            r"^a route names 'b', which is not an origin$",
        ),
        (
            lambda: Scenario(
                origins=(Origin("a"),),
                routes=(
                    Route("a", "GET", "/", (Reply(200),)),
                    Route("a", "GET", "/", (Reply(201),)),
                ),
            ),
            r"^two routes answer GET / at a$",
        ),
    ],
)
def test_a_scenario_that_cannot_be_served_is_refused(
    make: object, message: str
) -> None:
    """A mistake in a test's script fails where it is written."""
    assert callable(make)
    with pytest.raises(ValueError, match=message):
        make()


def test_a_scenario_names_its_origins_and_proxies() -> None:
    """Origins first, then proxies, in order; an origin is found by its name."""
    scenario = Scenario(
        origins=(Origin("b"), Origin("a")), proxies=(Proxy("p", ("u", "w")),)
    )
    assert scenario.names == ("b", "a", "p")
    assert scenario.origin("a") == Origin("a")
    assert scenario.origin("p") is None


def test_the_state_answers_arrivals_with_the_steps_in_order() -> None:
    """The last step repeats, unless the route says it does not."""
    first, second = Reply(500), Reply(200)
    scenario = Scenario(
        origins=(Origin("a", connections=(OnConnect.RESET, OnConnect.STALL)),),
        routes=(
            Route("a", "GET", "/r", (first, second)),
            Route("a", "GET", "/once", (first,), repeat=False),
        ),
    )
    state = ScenarioState(scenario)
    assert [state.step("a", "GET", "/r") for _ in range(3)] == [
        (0, 0, first),
        (0, 1, second),
        (0, 1, second),
    ]
    assert state.step("a", "GET", "/once") == (1, 0, first)
    assert state.step("a", "GET", "/once") is None
    assert state.step("a", "POST", "/r") is None
    assert [state.connection("a") for _ in range(3)] == [
        OnConnect.RESET,
        OnConnect.STALL,
        OnConnect.SERVE,
    ]


def test_an_incoming_header_is_found_without_regard_to_case() -> None:
    """The first value of a header, or `None`."""
    incoming = _in(headers=(("X-A", "1"), ("x-a", "2")))
    assert (incoming.header("x-A"), incoming.header("X-B")) == ("1", None)


# Helpers


def test_an_html_page_names_its_status() -> None:
    """An error page as a provider's server sends one."""
    page = html_page(503).decode()
    assert page.startswith("<!DOCTYPE html>")
    assert "<title>503 Service Unavailable</title>" in page


def test_the_throttling_header_is_in_pubchem_s_format() -> None:
    """The three indicators, each with its status and a percentage."""
    assert throttling() == (
        "X-Throttling-Control",
        (
            "Request Count status: Green (10%), Request Time status: Green (10%),"
            " Service status: Green (10%)"
        ),
    )
    statuses = (Throttle.YELLOW, Throttle.RED, Throttle.BLACK)
    assert throttling(*statuses, percents=(0, 1, 50)) == (
        "X-Throttling-Control",
        (
            "Request Count status: Yellow (0%), Request Time status: Red (1%),"
            " Service status: Black (50%)"
        ),
    )


def test_retry_after_comes_in_both_forms_and_any_text() -> None:
    """Seconds, an HTTP date, a date after the answer, and an absurd value."""
    assert retry_after(120) == ("Retry-After", "120")
    later = datetime(2026, 1, 1, 5, tzinfo=UTC)
    assert retry_after(later) == ("Retry-After", "Thu, 01 Jan 2026 05:00:00 GMT")
    assert retry_after(DateAfter(30)) == ("Retry-After", DateAfter(30))
    assert retry_after("1000000000000") == ("Retry-After", "1000000000000")
    eastern = later.astimezone(UTC) + timedelta(hours=0)
    assert http_date(eastern) == "Thu, 01 Jan 2026 05:00:00 GMT"


def test_the_other_header_helpers() -> None:
    """Redirects with an HTML body, a long-lived cookie, and both kinds of ETag."""
    reply = redirect(307, "", headers=(retry_after(5),))
    assert reply.headers == (("Location", ""), ("Retry-After", "5"))
    assert reply.body == html_page(307)
    assert set_cookie() == (
        "Set-Cookie",
        "ncbi_sid=fault-session; Path=/; Max-Age=31536000",
    )
    assert (strong_etag("a"), weak_etag("a")) == ('"a"', 'W/"a"')


def test_the_gzip_helpers_make_what_they_say() -> None:
    """Valid members, a truncated one, one with trailing bytes, and a bomb."""
    assert gzip.decompress(gzip_member(b"abc")) == b"abc"
    assert gzip_member(b"abc") == gzip_member(b"abc")
    assert gzip.decompress(gzip_members(b"ab", b"cd")) == b"abcd"
    with pytest.raises(EOFError):
        gzip.decompress(gzip_truncated(b"abc"))
    trailed = gzip_trailed(b"abc", b"junk")
    assert trailed.endswith(b"junk")
    with pytest.raises(gzip.BadGzipFile):
        gzip.decompress(trailed)
    bomb = gzip_bomb(3 * 1024 * 1024 + 5)
    assert len(bomb) * 500 < 3 * 1024 * 1024
    decoder = zlib.decompressobj(31)
    assert decoder.decompress(bomb) == bytes(3 * 1024 * 1024 + 5)
    assert decoder.eof


def test_seeded_bytes_are_the_same_for_a_seed_and_differ_between_seeds() -> None:
    """File contents drawn from a seed, with no random draw at run time."""
    assert seeded_bytes("a", 1000) == seeded_bytes("a", 1000)
    assert seeded_bytes("a", 10) == seeded_bytes("a", 1000)[:10]
    assert seeded_bytes("a", 1000) != seeded_bytes("b", 1000)
    assert len(seeded_bytes("a", 5 * 1024 * 1024)) == 5 * 1024 * 1024
