# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the network edge's events, `provsnap._net.events`."""

from datetime import UTC, datetime, timedelta, timezone

import pytest
from exact_errors import untyped
from pydantic import ValidationError

from provsnap._core.model import validation_message
from provsnap._net.errors import RedactedUrl
from provsnap._net.events import (
    EVENTS,
    AttemptEvent,
    ClosedEvent,
    GroupRate,
    HeaderState,
    HopEvent,
    NetEvent,
    OpenedEvent,
    ProxyInUse,
    ThrottleEvent,
    ThrottleStatus,
    TransportInfo,
    TrustSource,
    WaitEvent,
    WaitReason,
)
from provsnap._ports import Method

WALL = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)
TARGET = RedactedUrl("/rest/v1/core/entry/4HHB?key=REDACTED")

INFO = TransportInfo(
    contact="hello@scient.ing",
    default_contact=True,
    trust_source=TrustSource.OPENSSL_DEFAULT,
    ca_bundle_added=False,
    proxies=(ProxyInUse(origin="https://data.rcsb.org", proxy_host="proxy.example"),),
    library="httpx2",
    library_version="2.17.0",
)

EVERY_KIND: list[NetEvent] = [
    OpenedEvent(
        seq=0,
        monotonic=10.0,
        wall=WALL,
        transport=INFO,
        rates=(
            GroupRate(group="pubchem", rate=4.0),
            GroupRate(group="rcsb-api", rate=10),
        ),
    ),
    AttemptEvent(
        seq=1,
        monotonic=10.25,
        wall=WALL,
        origin="https://pubchem.ncbi.nlm.nih.gov",
        method=Method.GET,
        target=TARGET,
        attempt=1,
        status=200,
        body_bytes=512,
        throttling=ThrottleStatus.YELLOW,
    ),
    HopEvent(
        seq=2,
        monotonic=10.5,
        wall=WALL,
        origin="https://localhost:8443",
        method=Method.GET,
        target=RedactedUrl("/next"),
        attempt=1,
        hop=1,
        status=None,
        body_bytes=0,
        byte_range="bytes=100-",
        error="net.connect_failed",
        throttling=HeaderState.MISSING,
    ),
    WaitEvent(
        seq=3,
        monotonic=10.5,
        wall=WALL,
        origin="https://pubchem.ncbi.nlm.nih.gov",
        method=Method.POST,
        target=TARGET,
        attempt=2,
        group="pubchem",
        reason=WaitReason.HOST_LOCK,
        seconds=0.15,
    ),
    ThrottleEvent(
        seq=4,
        monotonic=11.0,
        wall=WALL,
        group="pubchem",
        status=ThrottleStatus.BLACK,
        rate=2.0,
        pause=10.0,
    ),
    ClosedEvent(seq=5, monotonic=12.0, wall=WALL),
]
"""One event of each kind."""


def test_the_kinds_and_their_vocabularies() -> None:
    """The closed lists that the events draw on."""
    assert [event.kind for event in EVERY_KIND] == [
        "opened",
        "attempt",
        "hop",
        "wait",
        "throttle",
        "closed",
    ]
    assert [status.value for status in ThrottleStatus] == [
        "green",
        "yellow",
        "red",
        "black",
    ]
    assert [state.value for state in HeaderState] == ["missing", "invalid"]
    assert [reason.value for reason in WaitReason] == [
        "rate",
        "retry",
        "pause",
        "host_lock",
    ]
    assert [source.value for source in TrustSource] == [
        "openssl_default",
        "truststore",
        "ssl_cert_file",
        "ssl_cert_dir",
        "ssl_cert_file_and_dir",
    ]


@pytest.mark.parametrize("event", EVERY_KIND, ids=lambda event: event.kind)
def test_an_event_round_trips_through_json(event: NetEvent) -> None:
    """Each event serializes as it is and validates back by its kind.

    The run journal will write and read it so.
    """
    assert EVENTS.validate_json(event.model_dump_json()) == event
    assert EVENTS.validate_python(event) == event


def test_an_event_holds_its_fields_as_given() -> None:
    """The defaults of a sent request's event, and the transport's report."""
    attempt = AttemptEvent(
        seq=0,
        monotonic=0.0,
        wall=WALL,
        origin="https://data.rcsb.org",
        method=Method.HEAD,
        target=RedactedUrl("/"),
        attempt=5,
        status=204,
        body_bytes=0,
    )
    assert (attempt.byte_range, attempt.error, attempt.throttling) == (None, None, None)
    opened = EVERY_KIND[0]
    assert isinstance(opened, OpenedEvent)
    assert opened.transport.contact == "hello@scient.ing"
    assert opened.transport.default_contact is True
    assert opened.transport.proxies[0].proxy_host == "proxy.example"
    assert opened.rates[1].rate == 10.0


def test_the_throttling_reading_parses_from_json() -> None:
    """A status and a reason for none are told apart by their value."""
    line = EVERY_KIND[1].model_dump_json().replace('"yellow"', '"missing"')
    parsed = EVENTS.validate_json(line)
    assert isinstance(parsed, AttemptEvent)
    assert parsed.throttling is HeaderState.MISSING
    red = EVENTS.validate_json(line.replace('"missing"', '"red"'))
    assert isinstance(red, AttemptEvent)
    assert red.throttling is ThrottleStatus.RED


def _message(build: object) -> str:
    with pytest.raises(ValidationError) as caught:
        untyped(build)()
    return validation_message(caught.value, "event", inside=True)


def _closed(**changes: object) -> ClosedEvent:
    fields: dict[str, object] = {"seq": 0, "monotonic": 1.0, "wall": WALL}
    fields.update(changes)
    return ClosedEvent(**untyped(fields))


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"wall": WALL.replace(tzinfo=None)}, "event.wall: the time is not in UTC"),
        (
            {"wall": WALL.astimezone(timezone(timedelta(hours=1)))},
            "event.wall: the time is not in UTC",
        ),
        ({"wall": WALL.isoformat()}, "event.wall: Input should be a valid datetime"),
        ({"seq": -1}, "event.seq: Input should be greater than or equal to 0"),
        ({"seq": 1.0}, "event.seq: Input should be a valid integer"),
        (
            {"monotonic": float("inf")},
            "event.monotonic: Input should be a finite number",
        ),
        ({"kind": "opened"}, "event.kind: Input should be 'closed'"),
        ({"extra": 1}, "event.extra: Extra inputs are not permitted"),
    ],
)
def test_a_bad_event_is_refused(changes: dict[str, object], message: str) -> None:
    """Times in UTC, a sequence from zero, finite numbers, and no other field."""
    assert _message(lambda: _closed(**changes)) == message


def test_a_wall_time_with_a_zero_offset_is_utc() -> None:
    """Any time zone whose offset is zero is UTC."""
    zero = timezone(timedelta(0), "Z")
    assert _closed(wall=WALL.replace(tzinfo=zero)).wall == WALL


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("status", 99, "event.status: Input should be greater than or equal to 100"),
        ("status", 600, "event.status: Input should be less than or equal to 599"),
        (
            "body_bytes",
            -1,
            "event.body_bytes: Input should be greater than or equal to 0",
        ),
        ("attempt", 0, "event.attempt: Input should be greater than or equal to 1"),
        ("method", "GET", "event.method: Input should be an instance of Method"),
        (
            "throttling",
            "green",
            (
                "event.throttling.str-enum[ThrottleStatus]: Input should be an"
                " instance of ThrottleStatus (and 1 more)"
            ),
        ),
    ],
)
def test_a_bad_request_field_is_refused(
    field: str, value: object, message: str
) -> None:
    """Statuses from 100 to 599, counts from zero, and attempts from one."""
    fields = EVERY_KIND[1].model_dump() | {field: value}
    assert _message(lambda: AttemptEvent(**untyped(fields))) == message


@pytest.mark.parametrize(
    ("build", "message"),
    [
        (
            lambda: HopEvent(**untyped(EVERY_KIND[2].model_dump() | {"hop": 0})),
            "event.hop: Input should be greater than or equal to 1",
        ),
        (
            lambda: WaitEvent(
                **untyped(EVERY_KIND[3].model_dump() | {"seconds": -0.5})
            ),
            "event.seconds: Input should be greater than or equal to 0",
        ),
        (
            lambda: ThrottleEvent(
                **untyped(EVERY_KIND[4].model_dump() | {"rate": 0.0})
            ),
            "event.rate: Input should be greater than 0",
        ),
        (
            lambda: ThrottleEvent(
                **untyped(EVERY_KIND[4].model_dump() | {"pause": 0.0})
            ),
            "event.pause: Input should be greater than 0",
        ),
        (
            lambda: GroupRate(group="pubchem", rate=float("nan")),
            "event.rate: Input should be a finite number",
        ),
    ],
)
def test_a_bad_count_or_length_is_refused(build: object, message: str) -> None:
    """A hop from one, a wait of no negative length, and positive rates and pauses."""
    assert _message(build) == message


def test_an_unknown_kind_does_not_parse() -> None:
    """The journal's reader knows each kind and no other."""
    line = EVERY_KIND[5].model_dump_json().replace('"closed"', '"reopened"')
    with pytest.raises(ValidationError) as caught:
        EVENTS.validate_json(line)
    assert validation_message(caught.value, "event") == (
        "event: Input tag 'reopened' found using 'kind' does not match any of the"
        " expected tags: 'opened', 'attempt', 'hop', 'wait', 'throttle', 'closed'"
    )


def test_an_event_cannot_change() -> None:
    """Every event is frozen."""
    with pytest.raises(ValidationError) as caught:
        untyped(EVERY_KIND[5]).seq = 9
    assert validation_message(caught.value, "event") == "seq: Instance is frozen"


PATTERN_GROUP = "String should match pattern '^[a-z0-9][a-z0-9._-]*$'"
NOT_AN_ORIGIN = "the text is not an origin's, such as https://data.rcsb.org"
NOT_A_HOST = "the text is not a host alone: a hostname or an IP address"


def _attempt(**changes: object) -> AttemptEvent:
    return AttemptEvent(**untyped(EVERY_KIND[1].model_dump() | changes))


def _info(**changes: object) -> TransportInfo:
    return TransportInfo(**untyped(INFO.model_dump() | changes))


@pytest.mark.parametrize(
    ("build", "message"),
    [
        (lambda: _attempt(origin="https://user:secret@data.rcsb.org"), NOT_AN_ORIGIN),
        (lambda: _attempt(origin="https://data.rcsb.org/"), NOT_AN_ORIGIN),
        (lambda: _attempt(origin="https://data.rcsb.org?key=secret"), NOT_AN_ORIGIN),
        (lambda: _attempt(origin="https://data.rcsb.org:443"), NOT_AN_ORIGIN),
        (lambda: _attempt(origin="https://localhost:08443"), NOT_AN_ORIGIN),
        (lambda: _attempt(origin="http://data.rcsb.org"), NOT_AN_ORIGIN),
        (lambda: _attempt(origin="data.rcsb.org"), NOT_AN_ORIGIN),
        (lambda: _attempt(origin="https://192.0.2.1"), NOT_AN_ORIGIN),
        (
            lambda: ProxyInUse(origin="https://u:p@data.rcsb.org", proxy_host="proxy"),
            NOT_AN_ORIGIN,
        ),
    ],
)
def test_an_origin_is_the_text_of_an_origin(build: object, message: str) -> None:
    """No user-info, path, query, or other scheme can be stored as an origin."""
    assert _message(build) == f"event.origin: {message}"


@pytest.mark.parametrize(
    "host",
    [
        "user:secret@proxy.example",
        "proxy.example:8080",
        "[::1]",
        "Proxy.Example",
        "proxy.example.",
        "proxy.example/x",
        "2001:DB8::1",
        "fe80::1%eth0",
        "10.0.0.256",
        "",
    ],
)
def test_a_proxy_is_recorded_by_its_host_alone(host: str) -> None:
    """No user-info, port, path, or bracket can be stored as a proxy's host."""
    assert _message(
        lambda: ProxyInUse(origin="https://data.rcsb.org", proxy_host=host)
    ) == (f"event.proxy_host: {NOT_A_HOST}")


@pytest.mark.parametrize("host", ["proxy.example", "10.0.0.1", "::1", "2001:db8::1"])
def test_a_proxy_s_host_may_be_a_name_or_an_address(host: str) -> None:
    """The host forms that the proxy parser gives."""
    proxy = ProxyInUse(origin="https://localhost:8443", proxy_host=host)
    assert (proxy.origin, proxy.proxy_host) == ("https://localhost:8443", host)


@pytest.mark.parametrize(
    ("build", "message"),
    [
        (
            lambda: WaitEvent(
                **untyped(EVERY_KIND[3].model_dump() | {"group": "Pubchem"})
            ),
            f"event.group: {PATTERN_GROUP}",
        ),
        (
            lambda: ThrottleEvent(
                **untyped(EVERY_KIND[4].model_dump() | {"group": "a b"})
            ),
            f"event.group: {PATTERN_GROUP}",
        ),
        (lambda: GroupRate(group="", rate=1.0), f"event.group: {PATTERN_GROUP}"),
        (
            lambda: _attempt(error="Net.timeout"),
            (
                "event.error: String should match pattern"
                " '^[a-z][a-z0-9_]*(\\.[a-z][a-z0-9_]*)*$'"
            ),
        ),
        (
            lambda: _attempt(error="net.timeout?token=secret"),
            (
                "event.error: String should match pattern"
                " '^[a-z][a-z0-9_]*(\\.[a-z][a-z0-9_]*)*$'"
            ),
        ),
        (
            lambda: _attempt(byte_range="bytes=0-1,5-9"),
            "event.byte_range: String should match pattern '^bytes=[0-9]+-[0-9]*$'",
        ),
        (
            lambda: _attempt(byte_range="bytes=-5"),
            "event.byte_range: String should match pattern '^bytes=[0-9]+-[0-9]*$'",
        ),
    ],
)
def test_a_name_a_code_or_a_range_has_its_grammar(build: object, message: str) -> None:
    """A group name, an error code, and a range are closed forms."""
    assert _message(build) == message


CONTACT_PATTERN = (
    "String should match pattern"
    " '^[\\x20-\\x27\\x2a-\\x3a\\x3c-\\x5b\\x5d-\\x7e]{1,128}$'"
)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"contact": "a(b)"}, f"event.contact: {CONTACT_PATTERN}"),
        ({"contact": "a;b"}, f"event.contact: {CONTACT_PATTERN}"),
        ({"contact": "a\\"}, f"event.contact: {CONTACT_PATTERN}"),
        ({"contact": "a\\)b"}, f"event.contact: {CONTACT_PATTERN}"),
        ({"contact": "a\nb"}, f"event.contact: {CONTACT_PATTERN}"),
        ({"contact": ""}, f"event.contact: {CONTACT_PATTERN}"),
        ({"contact": "x" * 129}, f"event.contact: {CONTACT_PATTERN}"),
        ({"contact": "\u00e9@example.org"}, f"event.contact: {CONTACT_PATTERN}"),
        (
            {"library": "httpx2 2"},
            (
                "event.library: String should match pattern"
                " '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'"
            ),
        ),
        (
            {"library_version": "2.17.0 (x)"},
            (
                "event.library_version: String should match pattern"
                " '^[A-Za-z0-9][A-Za-z0-9.+!_-]{0,63}$'"
            ),
        ),
    ],
)
def test_the_transport_s_report_has_its_grammar(
    changes: dict[str, object], message: str
) -> None:
    """A contact can go into a header comment; a library and a version are plain."""
    assert _message(lambda: _info(**changes)) == message


def test_a_contact_may_be_any_header_comment_text() -> None:
    """Printable ASCII but the three that would end or split a comment."""
    text = "Jane Doe <jane@example.org> +1-555 & co. x" * 3
    assert _info(contact=text[:128]).contact == text[:128]


def test_a_refused_event_shows_no_input() -> None:
    """The validation error leaves out the text it refused, which may be secret."""
    with pytest.raises(ValidationError) as caught:
        _attempt(origin="https://user:Kq7Zx@data.rcsb.org")
    assert "Kq7Zx" not in str(caught.value)
    with pytest.raises(ValidationError) as caught:
        ProxyInUse(origin="https://data.rcsb.org", proxy_host="user:Kq7Zx@proxy")
    assert "Kq7Zx" not in str(caught.value)
