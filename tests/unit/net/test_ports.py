# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the ports and their types, `provsnap._ports`.

The network's `Transport` and `Clock`; the store's `BlobStore`, `TableStore`,
and `Catalog`, with the catalog's rows of record sets and snapshots; and the
`SourceAdapter` with its `AdapterContext`. Each port is used through a fake
written as the port asks, which the type checker checks against the port, and
the value types of the adapter protocol are the core's own, exported again.
"""

import math
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Iterable,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone

import pyarrow as pa
import pytest
from exact_errors import raises_exactly, untyped

from provsnap import _ports
from provsnap._core import adapters
from provsnap._core.adapters import check_declarations
from provsnap._core.canonical import MAX_INTEGER, digest
from provsnap._core.errors import (
    IndexLockMismatchError,
    InternalError,
    PluginInvalidError,
)
from provsnap._core.model import freeze_object
from provsnap._core.recipe import NormalizedSource, Release
from provsnap._core.schema import Schema
from provsnap._core.selection import Pin
from provsnap._net.download import Downloaded, DownloadSink, FileHead
from provsnap._net.policy import POLICIES, PUBCHEM, GroupPolicy, ResumeRule
from provsnap._net.urls import ParsedUrl, UrlOrigin, parse_url
from provsnap._ports import (
    CALLER_HEADERS,
    MAX_ATTEMPTS,
    RESERVED_HEADERS,
    AdapterContext,
    BlobRecord,
    BlobStore,
    Catalog,
    Ceilings,
    Clock,
    ColumnRole,
    ContentEncoding,
    Credential,
    Headers,
    Method,
    NotModified,
    PartialRow,
    Plan,
    PlannedRequest,
    Promoted,
    RecordSetDeclaration,
    Request,
    Resolution,
    Response,
    ResponseClass,
    Retrieved,
    RevalidationRow,
    SelectionRule,
    SnapshotCatalog,
    SnapshotRow,
    SourceAdapter,
    StoreDownload,
    TableRecord,
    TableStore,
    TableWriter,
    Transport,
)
from provsnap._store.errors import BlobMismatchError

ORIGIN = UrlOrigin("data.rcsb.org")

VALUE = "s3cret-value"
"""A credential's value, which no `repr` may show."""


async def _body(*chunks: bytes) -> AsyncIterator[bytes]:
    for chunk in chunks:
        yield chunk


def _response(**changes: object) -> Response:
    fields: dict[str, object] = {
        "status": 200,
        "headers": Headers(),
        "content_encoding": ContentEncoding.IDENTITY,
        "body": _body(),
        "attempts_used": 1,
        "url": "https://data.rcsb.org/x",
    }
    fields.update(changes)
    return Response(**untyped(fields))


def test_the_constants() -> None:
    """Five attempts, and the closed list of headers a caller may set."""
    assert MAX_ATTEMPTS == 5
    assert {
        "accept",
        "content-type",
        "range",
        "if-range",
        "if-none-match",
    } == CALLER_HEADERS
    assert CALLER_HEADERS.isdisjoint(RESERVED_HEADERS)
    assert {"cookie", "accept-encoding", "host"} <= RESERVED_HEADERS
    assert "user-agent" not in RESERVED_HEADERS


def test_the_enumerations() -> None:
    """The methods, the response classes, and the encodings handed on."""
    assert [method.value for method in Method] == ["GET", "HEAD", "POST"]
    assert [kind.value for kind in ResponseClass] == ["api", "file"]
    assert [encoding.value for encoding in ContentEncoding] == ["identity", "gzip"]


def test_headers_are_looked_up_without_regard_to_case() -> None:
    """A field is found by any case of its name, and repeats are kept in order."""
    headers = Headers(
        [("Content-Type", "text/html"), ("Set-Cookie", "a=1"), ("set-cookie", "b=2")]
    )
    assert headers.get("content-type") == "text/html"
    assert headers.get("CONTENT-TYPE") == "text/html"
    assert headers.get_all("Set-Cookie") == ("a=1", "b=2")
    assert headers.get("set-cookie") == "a=1, b=2"
    assert headers.get("Location") is None
    assert headers.get_all("Location") == ()
    assert "SET-COOKIE" in headers
    assert "Location" not in headers
    assert untyped(1) not in headers
    assert list(headers) == [
        ("Content-Type", "text/html"),
        ("Set-Cookie", "a=1"),
        ("set-cookie", "b=2"),
    ]
    assert len(headers) == 3


def test_an_empty_value_is_a_value() -> None:
    """A field with an empty value is present."""
    headers = Headers([("ETag", "")])
    assert headers.get("etag") == ""
    assert "etag" in headers


def test_headers_compare_by_their_fields_in_order() -> None:
    """Names compare without regard to case; values and order count."""
    one = Headers([("A", "1"), ("b", "2")])
    assert one == Headers([("a", "1"), ("B", "2")])
    assert hash(one) == hash(Headers([("a", "1"), ("B", "2")]))
    assert one != Headers([("b", "2"), ("a", "1")])
    assert one != Headers([("a", "1"), ("b", "3")])
    assert one != untyped((("a", "1"), ("b", "2")))
    assert Headers() == Headers([])


def test_headers_show_their_names_only() -> None:
    """A value may hold a secret, so the `repr` leaves every value out."""
    headers = Headers(
        [("Location", "https://h/?sig=secret"), ("Set-Cookie", "s=secret")]
    )
    assert repr(headers) == "Headers(['Location', 'Set-Cookie'])"


def test_a_credential_never_shows_its_secret() -> None:
    """Its `repr` and `str` name the origin and the header, and nothing else."""
    credential = Credential(ORIGIN, "X-Api-Key", VALUE)
    shown = (
        "Credential(origin=UrlOrigin(host='data.rcsb.org', port=443),"
        " header='X-Api-Key')"
    )
    assert repr(credential) == shown
    assert str(credential) == shown
    assert credential.secret == VALUE
    assert VALUE not in shown
    assert credential == Credential(ORIGIN, "X-Api-Key", VALUE)


@pytest.mark.parametrize(
    "header", ["", "X Api", "X:Api", "X-Api\r\n", "é", untyped(b"X-Api-Key")]
)
def test_a_credential_header_is_a_token(header: str) -> None:
    """A header name with a separator or a space is no name."""
    with raises_exactly(
        InternalError, "a credential's header name must be an HTTP token"
    ):
        Credential(ORIGIN, header, "secret")


@pytest.mark.parametrize(
    "header", ["cookie", "Accept-Encoding", "Host", "Accept", "range"]
)
def test_a_credential_cannot_be_sent_as_a_header_that_others_set(header: str) -> None:
    """The transport's headers and the caller's are not a credential's."""
    with raises_exactly(
        InternalError, f"a credential may not be sent as the {header} header"
    ):
        Credential(ORIGIN, header, "secret")


@pytest.mark.parametrize("secret", ["", "a\nb", "a\rb", "\x00", "Ā", untyped(1)])
def test_a_credential_secret_is_a_header_value(secret: str) -> None:
    """An empty secret, or one with a line break, is misuse; it is never shown."""
    with raises_exactly(
        InternalError, "a credential's secret must be a header value that is not empty"
    ):
        Credential(ORIGIN, "Authorization", secret)


def test_a_credential_secret_may_hold_any_visible_text() -> None:
    """Printable ASCII, a tab, and the bytes above 127 are header text."""
    text = "Bearer a\tb~\xe9"
    assert Credential(ORIGIN, "Authorization", text).secret == text


def test_a_request_has_its_defaults() -> None:
    """No body, no credential, no caller header, and five attempts."""
    request = Request(
        method=Method.GET, url="https://h/", response_class=ResponseClass.API
    )
    assert request.reads_only is False
    assert request.headers == Headers()
    assert request.body is None
    assert request.credential is None
    assert request.attempts_left == MAX_ATTEMPTS
    assert request.deadline is None


@pytest.mark.parametrize("deadline", [0.001, 1, 120.0, 86_400])
def test_a_request_may_carry_its_deadline(deadline: float) -> None:
    """A positive, finite number of seconds, counted from admission."""
    request = Request(
        method=Method.GET,
        url="https://h/",
        response_class=ResponseClass.FILE,
        deadline=deadline,
    )
    assert request.deadline == deadline


@pytest.mark.parametrize(
    "deadline",
    [0, 0.0, -1.0, math.inf, math.nan, untyped(value=True), untyped("120")],
)
def test_a_deadline_is_a_positive_finite_number(deadline: float) -> None:
    """Anything else is misuse, and the message does not echo it."""
    with raises_exactly(
        InternalError,
        "a request's deadline must be a positive, finite number of seconds",
    ):
        Request(
            method=Method.GET,
            url="https://h/",
            response_class=ResponseClass.API,
            deadline=deadline,
        )


def test_a_request_may_name_the_origins_that_it_may_reach() -> None:
    """None by default, for every origin of the client; else one origin or more."""
    request = Request(
        method=Method.GET, url="https://h/", response_class=ResponseClass.API
    )
    assert request.origins is None
    other = UrlOrigin("files.rcsb.org")
    named = Request(
        method=Method.GET,
        url="https://h/",
        response_class=ResponseClass.API,
        origins=frozenset({ORIGIN, other}),
    )
    assert named.origins == frozenset({ORIGIN, other})


@pytest.mark.parametrize(
    "origins",
    [
        frozenset(),
        untyped({ORIGIN}),
        untyped((ORIGIN,)),
        untyped(frozenset({"https://data.rcsb.org"})),
    ],
    ids=["empty", "set", "tuple", "text"],
)
def test_a_request_s_origins_are_a_frozenset_of_origins(
    origins: frozenset[UrlOrigin],
) -> None:
    """Anything else is misuse, and the message does not echo it."""
    with raises_exactly(
        InternalError, "a request's origins are a frozenset of one UrlOrigin or more"
    ):
        Request(
            method=Method.GET,
            url="https://h/",
            response_class=ResponseClass.API,
            origins=origins,
        )


def test_a_post_may_carry_a_body_and_only_read() -> None:
    """A POST that only reads may be retried, and carries what the caller set."""
    credential = Credential(ORIGIN, "X-Api-Key", "secret")
    request = Request(
        method=Method.POST,
        url="https://data.rcsb.org/graphql",
        response_class=ResponseClass.API,
        reads_only=True,
        headers=Headers(
            [
                ("Content-Type", "application/json"),
                ("Accept", "application/json"),
                ("Range", "bytes=0-"),
                ("If-Range", '"abc"'),
            ]
        ),
        body=b"{}",
        credential=credential,
        attempts_left=1,
    )
    assert (request.body, request.credential, request.attempts_left) == (
        b"{}",
        credential,
        1,
    )


@pytest.mark.parametrize("method", [Method.GET, Method.HEAD])
def test_only_a_post_carries_a_body(method: Method) -> None:
    """A GET or a HEAD with a body is misuse."""
    with raises_exactly(InternalError, f"a {method} request carries no body"):
        Request(
            method=method, url="https://h/", response_class=ResponseClass.API, body=b""
        )


@pytest.mark.parametrize("method", [Method.GET, Method.HEAD])
def test_only_a_post_is_marked_as_reading_only(method: Method) -> None:
    """A GET or a HEAD always only reads, and is not marked."""
    with raises_exactly(
        InternalError, f"a {method} request is not marked as one that only reads"
    ):
        Request(
            method=method,
            url="https://h/",
            response_class=ResponseClass.API,
            reads_only=True,
        )


@pytest.mark.parametrize(
    "name", ["Cookie", "User-Agent", "Accept-Encoding", "Host", "Authorization", "X-A"]
)
def test_a_caller_sets_only_its_own_headers(name: str) -> None:
    """Every other header is the transport's, and `Cookie` is no one's."""
    with raises_exactly(InternalError, f"a caller may not set the {name} header"):
        Request(
            method=Method.GET,
            url="https://h/",
            response_class=ResponseClass.FILE,
            headers=Headers([(name, "x")]),
        )


def test_a_caller_sets_a_header_once() -> None:
    """Two fields of one name, in any case, are misuse."""
    with raises_exactly(InternalError, "a request sets the range header twice"):
        Request(
            method=Method.GET,
            url="https://h/",
            response_class=ResponseClass.FILE,
            headers=Headers([("Range", "bytes=0-"), ("range", "bytes=1-")]),
        )


@pytest.mark.parametrize("value", ["a\r\nX-Injected: 1", "a\nb", "\x00", "\x7f", "Ā"])
def test_a_header_value_holds_no_line_break(value: str) -> None:
    """A value that could end the header, or that is not header text, is misuse."""
    with raises_exactly(
        InternalError, "the Accept header holds a character that a header value may not"
    ):
        Request(
            method=Method.GET,
            url="https://h/",
            response_class=ResponseClass.API,
            headers=Headers([("Accept", value)]),
        )


@pytest.mark.parametrize(
    ("attempts", "shown"),
    [
        (0, "0"),
        (6, "6"),
        (-1, "-1"),
        (untyped(value=True), "a bool"),
        (untyped(2.0), "a float"),
    ],
)
def test_a_request_uses_from_one_to_five_attempts(attempts: int, shown: str) -> None:
    """No call gets more than five attempts, and every call gets one."""
    with raises_exactly(
        InternalError, f"a request may use from 1 to 5 attempts, not {shown}"
    ):
        Request(
            method=Method.GET,
            url="https://h/",
            response_class=ResponseClass.API,
            attempts_left=attempts,
        )


def test_a_request_shows_its_url_redacted_and_no_body() -> None:
    """Its `repr` is safe in a traceback."""
    get = Request(
        method=Method.GET,
        url="https://user:secret@h/a?token=secret",
        response_class=ResponseClass.FILE,
    )
    assert repr(get) == "Request(GET 'https://h/a?token=REDACTED', file, no body)"
    post = Request(
        method=Method.POST,
        url="https://h/",
        response_class=ResponseClass.API,
        body=b"ab",
    )
    assert repr(post) == "Request(POST 'https://h/', api, 2 bytes of body)"


@pytest.mark.parametrize("status", [100, 204, 304, 599])
def test_a_response_status_is_from_100_to_599(status: int) -> None:
    """Every status in the range of RFC 9110 is a status."""
    assert _response(status=status).status == status


@pytest.mark.parametrize(
    ("status", "shown"), [(99, "99"), (600, "600"), (untyped(value=True), "a bool")]
)
def test_a_response_status_out_of_range_is_misuse(status: int, shown: str) -> None:
    """A transport that reports another number has a defect."""
    with raises_exactly(
        InternalError, f"a response's status is from 100 to 599, not {shown}"
    ):
        _response(status=status)


@pytest.mark.parametrize("attempts", [1, 5])
def test_a_response_used_from_one_to_five_attempts(attempts: int) -> None:
    """The count includes the attempt that gave the response."""
    assert _response(attempts_used=attempts).attempts_used == attempts


@pytest.mark.parametrize(
    ("attempts", "shown"), [(0, "0"), (6, "6"), (untyped("1"), "a str")]
)
def test_a_response_attempt_count_out_of_range_is_misuse(
    attempts: int, shown: str
) -> None:
    """A response comes from one attempt at least and five at most."""
    with raises_exactly(
        InternalError, f"a response used from 1 to 5 attempts, not {shown}"
    ):
        _response(attempts_used=attempts)


def test_responses_compare_by_identity() -> None:
    """A response holds a live body, so two are never equal by value."""
    response = _response()
    assert response == response  # noqa: PLR0124 - the comparison is the point
    assert response != _response()


@pytest.mark.parametrize(
    "url",
    [
        "https://h/",
        "https://data.rcsb.org/x?api_key=s3cret&page=2",
        "https://localhost:8443/a/c?q=1",
        "https://h//x",
        "https://h/C%5BC@H%5D(N)O",
    ],
)
def test_a_response_s_url_is_canonical_text(url: str) -> None:
    """The final URL is kept as `parse_url` gives its text."""
    assert _response(url=url).url == url


@pytest.mark.parametrize(
    "url",
    [
        untyped(None),
        untyped(b"https://h/"),
        "",
        "http://h/",
        "https://h",
        "https://h/x?",
        "https://H/x",
        "https://h:443/x",
        "https://u:p@h/x",
        "https://h/a/../b",
        "https://h/%7Ex",
        "https://h/x#part",
        "https://h/a b",
    ],
    ids=[
        "none",
        "bytes",
        "empty",
        "http",
        "no-path",
        "empty-query",
        "upper-case-host",
        "default-port",
        "user-info",
        "dot-segment",
        "encoded-unreserved",
        "fragment",
        "space",
    ],
)
def test_a_response_s_url_must_be_canonical_text(url: str) -> None:
    """Any other text is misuse, and the message shows none of it."""
    with raises_exactly(
        InternalError,
        "a response's URL must be the canonical text that parse_url gives",
    ):
        _response(url=url)


def test_a_response_shows_its_url_redacted_and_no_header_value() -> None:
    """A query value and a header value may each hold a secret."""
    response = _response(
        url="https://h/a?token=s3cret",
        headers=Headers([("Set-Cookie", "s=s3cret")]),
    )
    assert repr(response) == (
        "Response(200 'https://h/a?token=REDACTED', identity, attempts_used=1)"
    )


@pytest.mark.parametrize("value", [" x", "x ", "\tx", "x\t", " ", "\t"])
def test_a_header_value_neither_begins_nor_ends_with_white_space(value: str) -> None:
    """The field value of RFC 9110, for a caller's header and a credential's secret.

    Such a value would fail in the HTTP library as a request that breaks
    HTTP, so it is refused where the request is made, before any transport.
    """
    with raises_exactly(
        InternalError, "the Accept header holds a character that a header value may not"
    ):
        Request(
            method=Method.GET,
            url="https://h/",
            response_class=ResponseClass.API,
            headers=Headers([("Accept", value)]),
        )
    with raises_exactly(
        InternalError, "a credential's secret must be a header value that is not empty"
    ):
        Credential(ORIGIN, "X-Api-Key", value)


@pytest.mark.parametrize("value", ["", "a b", "a\tb", "x", "é"])
def test_a_header_value_may_hold_white_space_inside(value: str) -> None:
    """Spaces and tabs between visible characters, and obs-text, are allowed.

    A caller's header may be empty, as RFC 9110 allows; a secret may not.
    """
    request = Request(
        method=Method.GET,
        url="https://h/",
        response_class=ResponseClass.API,
        headers=Headers([("Accept", value)]),
    )
    assert request.headers.get("Accept") == value
    if value:
        assert Credential(ORIGIN, "X-Api-Key", value).secret == value


class _OneResponse:
    """A transport, written as the port asks, that answers every request alike."""

    def __init__(self) -> None:
        self.sent: list[Request] = []
        self.closed = 0

    @asynccontextmanager
    async def send(self, request: Request) -> AsyncGenerator[Response]:
        self.sent.append(request)
        try:
            yield Response(
                status=200,
                headers=Headers([("Content-Length", "2")]),
                content_encoding=ContentEncoding.IDENTITY,
                body=_body(b"o", b"k"),
                attempts_used=1,
                url="https://h/",
            )
        finally:
            self.closed += 1


@pytest.mark.anyio
async def test_a_transport_hands_back_a_response_in_a_context() -> None:
    """The port's one operation yields the response and closes it on exit."""
    implementation = _OneResponse()
    transport: Transport = implementation
    request = Request(
        method=Method.GET, url="https://h/", response_class=ResponseClass.API
    )
    async with transport.send(request) as response:
        assert response.status == 200
        assert [chunk async for chunk in response.body] == [b"o", b"k"]
        assert implementation.closed == 0
    assert implementation.sent == [request]
    assert implementation.closed == 1


@pytest.mark.parametrize(
    "name", ["Accept\r\nX-Injected", "Ac cept", "", "Acc:ept", untyped(b"Accept")]
)
def test_a_header_name_is_a_token(name: str) -> None:
    """A name that is not a token is refused without being shown."""
    with raises_exactly(
        InternalError, "a request sets a header whose name is not an HTTP token"
    ):
        Request(
            method=Method.GET,
            url="https://h/",
            response_class=ResponseClass.API,
            headers=Headers([(name, "x")]),
        )


def test_a_header_value_is_text() -> None:
    """A value that is not a string is refused like one with a line break."""
    with raises_exactly(
        InternalError, "the Accept header holds a character that a header value may not"
    ):
        Request(
            method=Method.GET,
            url="https://h/",
            response_class=ResponseClass.API,
            headers=Headers([("Accept", untyped(b"x"))]),
        )


@pytest.mark.parametrize("method", [untyped("GET"), untyped("DELETE"), untyped(None)])
def test_a_request_s_method_is_a_method(method: Method) -> None:
    """A method is one of the three, and a string that names one is not."""
    with raises_exactly(InternalError, "a request's method must be a Method"):
        Request(method=method, url="https://h/", response_class=ResponseClass.API)


def test_a_request_shows_a_url_that_parses_with_its_host() -> None:
    """An `@` in the path, as SMILES writes one, costs the `repr` no host."""
    request = Request(
        method=Method.GET,
        url="https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound/smiles/C[C@H](N)O/cids/JSON",
        response_class=ResponseClass.API,
    )
    assert repr(request) == (
        "Request(GET 'https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound/smiles/"
        "C%5BC@H%5D(N)O/cids/JSON', api, no body)"
    )


# The store's types.

RAW = digest(b"\x1f\x8b raw")
CONTENT = digest(b"content")
KEY = digest(b"https://files.rcsb.org/pub/x.gz")
CREATED = datetime(2026, 12, 3, 10, 15, tzinfo=UTC)

NOT_DIGESTS = [
    "",
    RAW.upper(),
    RAW.removeprefix("sha256:"),
    f"{RAW}\n",
    untyped(None),
    untyped(RAW.encode()),
]
"""Values that are no digest string."""


def _partial(**changes: object) -> PartialRow:
    fields: dict[str, object] = {
        "name": "partial-" + "0" * 32,
        "request_key": KEY,
        "length": 10,
        "etag": '"a1"',
        "last_modified": "Thu, 03 Dec 2026 10:15:00 GMT",
        "final_url_key": KEY,
        "created": CREATED,
    }
    fields.update(changes)
    return PartialRow(**untyped(fields))


def test_a_blob_record_holds_two_digests_and_a_size() -> None:
    """A record is plain, frozen, and compared by value."""
    record = BlobRecord(raw_sha256=RAW, size=0, content_sha256=CONTENT)
    assert record == BlobRecord(raw_sha256=RAW, size=0, content_sha256=CONTENT)
    assert hash(record) == hash(
        BlobRecord(raw_sha256=RAW, size=0, content_sha256=CONTENT)
    )
    assert repr(record) == (
        f"BlobRecord(raw_sha256={RAW!r}, size=0, content_sha256={CONTENT!r})"
    )


@pytest.mark.parametrize("value", NOT_DIGESTS)
def test_a_blob_record_needs_digest_strings(value: str) -> None:
    """Each digest is checked, and the message does not echo it."""
    with raises_exactly(InternalError, "a blob's raw_sha256 must be a digest string"):
        BlobRecord(raw_sha256=value, size=1, content_sha256=CONTENT)
    with raises_exactly(
        InternalError, "a blob's content_sha256 must be a digest string"
    ):
        BlobRecord(raw_sha256=RAW, size=1, content_sha256=value)


@pytest.mark.parametrize(
    "size", [-1, untyped(1.0), untyped(value=True), untyped("1"), untyped(None)]
)
def test_a_blob_record_s_size_is_whole_bytes(size: int) -> None:
    """A size is a whole number of bytes, zero or more."""
    with raises_exactly(
        InternalError, "a blob's size is a whole number of bytes, zero or more"
    ):
        BlobRecord(raw_sha256=RAW, size=size, content_sha256=CONTENT)


def test_a_promotion_says_whether_it_healed() -> None:
    """A promotion's result is the blob and a flag."""
    record = BlobRecord(raw_sha256=RAW, size=3, content_sha256=CONTENT)
    assert Promoted(blob=record, healed=True).healed is True
    with raises_exactly(InternalError, "a promotion's blob is a BlobRecord"):
        Promoted(blob=untyped(RAW), healed=False)
    with raises_exactly(InternalError, "a promotion's healed flag is a bool"):
        Promoted(blob=record, healed=untyped(1))


def test_not_modified_hides_its_etag() -> None:
    """The ETag is a header value as served, so its `repr` shows the attempts only."""
    answer = NotModified(etag='"secret-etag"', attempts=2)
    assert repr(answer) == "NotModified(2 attempts)"
    assert str(answer) == "NotModified(2 attempts)"
    assert (answer.etag, answer.attempts) == ('"secret-etag"', 2)
    assert answer == NotModified(etag='"secret-etag"', attempts=2)


def test_not_modified_checks_its_fields() -> None:
    """The ETag is text, and at least one attempt was sent."""
    with raises_exactly(InternalError, "the ETag of a 304 is text"):
        NotModified(etag=untyped(b'"e"'), attempts=1)
    for attempts in (0, -1, untyped(value=True), untyped(1.0)):
        with raises_exactly(
            InternalError, "a download that was not modified sent one attempt or more"
        ):
            NotModified(etag='"e"', attempts=attempts)


def test_a_partial_row_keeps_no_url_and_hides_its_validators() -> None:
    """The row keeps two URL digests, and its `repr` names the validators only."""
    row = _partial()
    assert repr(row) == (
        f"PartialRow(partial-{'0' * 32}, request {KEY}, 10 bytes, validators"
        " ['ETag', 'Last-Modified'])"
    )
    bare = _partial(etag=None, last_modified=None, length=0)
    assert repr(bare) == (
        f"PartialRow(partial-{'0' * 32}, request {KEY}, 0 bytes, validators [])"
    )
    other = timezone(timedelta(hours=-5))
    assert _partial(created=CREATED.astimezone(other)) == row


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"name": None}, "a partial's name is text"),
        (
            {"request_key": RAW.upper()},
            "a partial's request key must be a digest string",
        ),
        ({"length": -1}, "a partial's length is a whole number of bytes, zero or more"),
        ({"etag": b'"a"'}, "a partial's ETag is text or None"),
        ({"last_modified": 1}, "a partial's Last-Modified is text or None"),
        (
            {"final_url_key": "https://h/x"},
            "a partial's final URL key must be a digest string",
        ),
        (
            {"created": datetime(2026, 12, 3)},  # noqa: DTZ001 - a naive time is the case
            "a partial's time of creation is an aware datetime",
        ),
        (
            {"created": "2026-12-03"},
            "a partial's time of creation is an aware datetime",
        ),
    ],
)
def test_a_partial_row_checks_its_fields(
    changes: dict[str, object], message: str
) -> None:
    """Each field has its form, and a message never echoes a value."""
    with raises_exactly(InternalError, message):
        _partial(**changes)


def test_a_revalidation_row_hides_its_etag() -> None:
    """The ETag is a header value as served."""
    row = RevalidationRow(request_key=KEY, raw_sha256=RAW, etag='"a1"')
    assert repr(row) == f"RevalidationRow(request {KEY}, blob {RAW})"
    assert row.etag == '"a1"'
    with raises_exactly(
        InternalError, "a revalidation's request key must be a digest string"
    ):
        RevalidationRow(request_key="key", raw_sha256=RAW, etag='"a1"')
    with raises_exactly(
        InternalError, "a revalidation's raw_sha256 must be a digest string"
    ):
        RevalidationRow(request_key=KEY, raw_sha256=RAW.upper(), etag='"a1"')
    with raises_exactly(InternalError, "a revalidation's ETag is text"):
        RevalidationRow(request_key=KEY, raw_sha256=RAW, etag=untyped(None))


# The store's ports, written as they ask.


class _Sink:
    """A download's sink in memory, for a port written as it asks."""

    def __init__(self) -> None:
        self.data = bytearray()

    def held(self) -> int:
        return len(self.data)

    def read_back(self) -> Iterable[bytes]:
        return [bytes(self.data)]

    def append(self, data: bytes) -> None:
        self.data += data

    def start_over(self, head: FileHead) -> None:
        del head
        self.data.clear()


@dataclass
class _Download:
    """The store's side of one download, written as the port asks."""

    request_key: str
    sink: DownloadSink
    partial: FileHead | None
    etag: str | None
    record: BlobRecord
    taken: list[NotModified] = field(default_factory=list)

    async def promote(self, downloaded: Downloaded) -> Promoted:
        assert downloaded.raw_sha256 == self.record.raw_sha256
        return Promoted(blob=self.record, healed=False)

    async def take_stored(self, answer: NotModified) -> BlobRecord:
        self.taken.append(answer)
        return self.record


class _OneBlob:
    """A blob store, written as the port asks, that holds one blob."""

    def __init__(self, record: BlobRecord, data: bytes) -> None:
        self.record = record
        self.data = data
        self.opened: list[tuple[ParsedUrl, bool, int]] = []

    async def has_blob(self, raw_sha256: str) -> bool:
        return raw_sha256 == self.record.raw_sha256

    async def find_blob(self, content_sha256: str) -> BlobRecord | None:
        return self.record if content_sha256 == self.record.content_sha256 else None

    async def read_blob(self, raw_sha256: str) -> AsyncGenerator[bytes]:
        # A blob that is not whole, here a missing one, is an integrity error.
        if raw_sha256 != self.record.raw_sha256:
            msg = f"the blob {raw_sha256} is missing from the store"
            raise BlobMismatchError(msg)
        yield self.data[:2]
        yield self.data[2:]

    async def put_body(
        self, body: bytes, content_encoding: ContentEncoding
    ) -> Promoted:
        assert (body, content_encoding) == (self.data, ContentEncoding.GZIP)
        return Promoted(blob=self.record, healed=True)

    async def preflight(self, total: int) -> None:
        assert total >= 0

    @asynccontextmanager
    async def open_download(
        self, url: ParsedUrl, *, policy: GroupPolicy, unpacked: int = 0
    ) -> AsyncGenerator[StoreDownload]:
        # The store reads the resume rule of the URL's host, and nothing else.
        host = next((host for host in policy.hosts if host.origin == url.origin), None)
        if host is None:
            msg = "the URL's origin is not among the policy's hosts"
            raise InternalError(msg)
        self.opened.append((url, host.resume is ResumeRule.STRONG_ETAG, unpacked))
        yield _Download(KEY, _Sink(), None, '"a1"', self.record)


@pytest.mark.anyio
async def test_a_blob_store_is_used_through_its_port() -> None:
    """Each operation is awaited, and a download ends through its own context."""
    record = BlobRecord(raw_sha256=RAW, size=5, content_sha256=CONTENT)
    implementation = _OneBlob(record, b"\x1f\x8b raw")
    store: BlobStore = implementation
    assert await store.has_blob(RAW)
    assert not await store.has_blob(CONTENT)
    assert await store.find_blob(CONTENT) == record
    assert [chunk async for chunk in store.read_blob(RAW)] == [b"\x1f\x8b", b" raw"]
    with raises_exactly(
        BlobMismatchError, f"the blob {CONTENT} is missing from the store"
    ):
        assert [chunk async for chunk in store.read_blob(CONTENT)] == []
    assert await store.put_body(b"\x1f\x8b raw", ContentEncoding.GZIP) == Promoted(
        blob=record, healed=True
    )
    await store.preflight(0)
    url = parse_url("https://files.rcsb.org/pub/x.gz", [UrlOrigin("files.rcsb.org")])
    policy = POLICIES.group_for(url.origin)
    async with store.open_download(url, policy=policy, unpacked=7) as download:
        assert (download.request_key, download.partial, download.etag) == (
            KEY,
            None,
            '"a1"',
        )
        download.sink.append(b"ab")
        assert download.sink.held() == 2
        answer = NotModified(etag='"a1"', attempts=1)
        assert await download.take_stored(answer) == record
    assert implementation.opened == [(url, True, 7)]
    with raises_exactly(
        InternalError, "the URL's origin is not among the policy's hosts"
    ):
        async with store.open_download(url, policy=PUBCHEM):
            pass


class _Rows:
    """A catalog in memory, written as the port asks."""

    def __init__(self) -> None:
        self.blobs: dict[str, BlobRecord] = {}
        self.served: set[tuple[str, ContentEncoding]] = set()
        self.partial_rows: dict[str, PartialRow] = {}
        self.revalidations: dict[str, RevalidationRow] = {}

    async def blob(self, raw_sha256: str) -> BlobRecord | None:
        return self.blobs.get(raw_sha256)

    async def blobs_with_content(self, content_sha256: str) -> tuple[BlobRecord, ...]:
        rows = (
            row for row in self.blobs.values() if row.content_sha256 == content_sha256
        )
        return tuple(sorted(rows, key=lambda row: row.raw_sha256))

    async def encodings(self, raw_sha256: str) -> frozenset[ContentEncoding]:
        return frozenset(encoding for raw, encoding in self.served if raw == raw_sha256)

    async def add_blob(
        self,
        blob: BlobRecord,
        encoding: ContentEncoding,
        *,
        revalidation: RevalidationRow | None = None,
        partial: str | None = None,
    ) -> None:
        self.blobs.setdefault(blob.raw_sha256, blob)
        self.served.add((blob.raw_sha256, encoding))
        if revalidation is not None:
            self.revalidations[revalidation.request_key] = revalidation
        if partial is not None:
            self.partial_rows.pop(partial, None)

    async def remove_blob(self, raw_sha256: str) -> None:
        self.blobs.pop(raw_sha256, None)
        self.served = {pair for pair in self.served if pair[0] != raw_sha256}
        await self.drop_revalidations(raw_sha256)

    async def partials(self, request_key: str) -> tuple[PartialRow, ...]:
        rows = (
            row for row in self.partial_rows.values() if row.request_key == request_key
        )
        return tuple(sorted(rows, key=lambda row: row.name))

    async def put_partial(self, row: PartialRow) -> None:
        self.partial_rows[row.name] = row

    async def remove_partial(self, name: str) -> None:
        self.partial_rows.pop(name, None)

    async def revalidation(self, request_key: str) -> RevalidationRow | None:
        return self.revalidations.get(request_key)

    async def drop_revalidations(self, raw_sha256: str) -> None:
        for key, row in list(self.revalidations.items()):
            if row.raw_sha256 == raw_sha256:
                del self.revalidations[key]

    async def add_rebuilt_blobs(self, blobs: Sequence[BlobRecord]) -> None:
        for blob in blobs:
            self.blobs[blob.raw_sha256] = blob


@pytest.mark.anyio
async def test_a_catalog_is_used_through_its_port() -> None:
    """Each transaction is awaited, and only plain types cross the port."""
    catalog: Catalog = _Rows()
    record = BlobRecord(raw_sha256=RAW, size=5, content_sha256=CONTENT)
    row = _partial()
    await catalog.put_partial(row)
    assert await catalog.partials(KEY) == (row,)
    revalidation = RevalidationRow(request_key=KEY, raw_sha256=RAW, etag='"a1"')
    await catalog.add_blob(
        record, ContentEncoding.GZIP, revalidation=revalidation, partial=row.name
    )
    assert await catalog.blob(RAW) == record
    assert await catalog.blobs_with_content(CONTENT) == (record,)
    assert await catalog.encodings(RAW) == {ContentEncoding.GZIP}
    assert await catalog.partials(KEY) == ()
    assert await catalog.revalidation(KEY) == revalidation
    await catalog.drop_revalidations(RAW)
    assert await catalog.revalidation(KEY) is None
    revalidation_again = RevalidationRow(request_key=KEY, raw_sha256=RAW, etag='"a2"')
    await catalog.add_blob(
        record, ContentEncoding.IDENTITY, revalidation=revalidation_again
    )
    await catalog.remove_blob(RAW)
    assert await catalog.blob(RAW) is None
    assert await catalog.encodings(RAW) == frozenset()
    assert await catalog.revalidation(KEY) is None
    await catalog.add_rebuilt_blobs([record])
    assert await catalog.blob(RAW) == record
    await catalog.put_partial(row)
    await catalog.remove_partial(row.name)
    assert await catalog.partials(KEY) == ()


# The value types of the adapter protocol, exported again.

CORE_VALUE_TYPES = [
    "AdapterDeclarations",
    "Ceilings",
    "ColumnRole",
    "ContentEncoding",
    "Inputs",
    "MissingReason",
    "Plan",
    "PlannedRequest",
    "RecordSetDeclaration",
    "ResponseClass",
    "Retrieved",
    "SelectionPart",
    "SelectionRule",
    "Tier",
]
"""The names that the ports export again from `provsnap._core.adapters`."""


@pytest.mark.parametrize("name", CORE_VALUE_TYPES)
def test_the_ports_re_export_the_core_s_value_types(name: str) -> None:
    """The same objects, so that members compare by identity across the layers."""
    assert getattr(_ports, name) is getattr(adapters, name)
    assert name in _ports.__all__


def test_the_two_enumerations_are_the_core_s() -> None:
    """The network edge and the store compare these members by identity."""
    assert ResponseClass is adapters.ResponseClass
    assert ContentEncoding is adapters.ContentEncoding
    assert ResponseClass.FILE is adapters.ResponseClass.FILE
    assert ContentEncoding.GZIP is adapters.ContentEncoding.GZIP


def test_the_ports_name_what_they_export() -> None:
    """Every name of `__all__` is defined, and the six ports are among them."""
    for name in _ports.__all__:
        assert hasattr(_ports, name), name
    ports = {
        "Transport",
        "BlobStore",
        "TableStore",
        "Catalog",
        "Clock",
        "SourceAdapter",
    }
    assert ports <= set(_ports.__all__)


# The store's types for tables and snapshots.


def _declaration() -> RecordSetDeclaration:
    schema = pa.schema(
        [
            pa.field("_id", pa.string(), nullable=False),
            pa.field("_public_on", pa.date32()),
            pa.field("_public_precision", pa.string(), nullable=False),
        ]
    )
    return RecordSetDeclaration(
        schema=schema,
        roles={
            "_id": ColumnRole(role="key"),
            "_public_on": ColumnRole(
                role="date.public", basis="first", bound="exact", accession=True
            ),
        },
        hashed=frozenset(schema.names),
        id_prefix="demo.item",
        tier="forward",
        inputs="observed",
        selected_by=None,
    )


def _rule() -> SelectionRule:
    return SelectionRule(
        parts=frozenset({"ids"}),
        id_pattern="^[a-z0-9]{4}$",
        default_record_sets=frozenset({"items"}),
    )


ROOT = digest(b"root")
LICENSE_ROOT = digest(b"license root")
SCHEMA_SHA256 = digest(b"schema")


def _table(**changes: object) -> TableRecord:
    fields: dict[str, object] = {
        "digest": RAW,
        "name": "demo.items",
        "records": 2,
        "schema_sha256": SCHEMA_SHA256,
        "root_sha256": ROOT,
        "license_root_sha256": LICENSE_ROOT,
    }
    fields.update(changes)
    return TableRecord(**untyped(fields))


def test_a_table_record_holds_its_digests_and_count() -> None:
    """A record is plain, frozen, and compared by value."""
    record = _table()
    assert record == _table()
    assert hash(record) == hash(_table())
    assert _table(records=0).records == 0
    assert _table(records=MAX_INTEGER).records == MAX_INTEGER


@pytest.mark.parametrize(
    ("member", "message"),
    [
        ("digest", "a table's record-set digest must be a digest string"),
        ("schema_sha256", "a table's schema_sha256 must be a digest string"),
        ("root_sha256", "a table's root_sha256 must be a digest string"),
        (
            "license_root_sha256",
            "a table's license_root_sha256 must be a digest string",
        ),
    ],
)
@pytest.mark.parametrize("value", NOT_DIGESTS)
def test_a_table_record_needs_digest_strings(
    member: str, message: str, value: str
) -> None:
    """Each digest is checked, and the message does not echo it."""
    with raises_exactly(InternalError, message):
        _table(**{member: value})


@pytest.mark.parametrize(
    "name", ["items", "Demo.items", "demo.items\n", "demo.", "", untyped(None)]
)
def test_a_table_record_names_a_record_set(name: str) -> None:
    """The informative name is still a record-set name."""
    with raises_exactly(InternalError, "a table's name is a record-set name"):
        _table(name=name)


@pytest.mark.parametrize(
    "records", [-1, MAX_INTEGER + 1, untyped(value=True), untyped(2.0)]
)
def test_a_table_record_counts_its_records(records: int) -> None:
    """A count of the lock's integer domain."""
    with raises_exactly(
        InternalError, f"a table's records are an integer from 0 to {MAX_INTEGER}"
    ):
        _table(records=records)


def test_a_snapshot_row_names_its_record_sets_by_digest() -> None:
    """A snapshot with no record set has an empty set."""
    row = SnapshotRow(snapshot_id=RAW, record_sets=frozenset({ROOT, LICENSE_ROOT}))
    assert row == SnapshotRow(
        snapshot_id=RAW, record_sets=frozenset({LICENSE_ROOT, ROOT})
    )
    assert SnapshotRow(snapshot_id=RAW, record_sets=frozenset()).record_sets == set()


@pytest.mark.parametrize("value", NOT_DIGESTS)
def test_a_snapshot_row_needs_a_snapshot_id(value: str) -> None:
    """The snapshot ID is a digest string."""
    with raises_exactly(InternalError, "a snapshot ID must be a digest string"):
        SnapshotRow(snapshot_id=value, record_sets=frozenset())


@pytest.mark.parametrize(
    "record_sets",
    [
        untyped({ROOT}),
        untyped((ROOT,)),
        untyped(frozenset({"x"})),
        untyped(frozenset({ROOT, 1})),
    ],
)
def test_a_snapshot_row_s_record_sets_are_digests(record_sets: frozenset[str]) -> None:
    """A `frozenset` of digest strings, and nothing else."""
    with raises_exactly(
        InternalError, "a snapshot's record sets are a frozenset of digest strings"
    ):
        SnapshotRow(snapshot_id=RAW, record_sets=record_sets)


class _SnapshotRows:
    """The catalog's rows of record sets and snapshots in memory, as the port asks."""

    def __init__(self) -> None:
        self.tables: dict[str, TableRecord] = {}
        self.snapshots: dict[str, SnapshotRow] = {}

    async def record_set(self, digest: str) -> TableRecord | None:
        return self.tables.get(digest)

    async def add_record_set(self, table: TableRecord) -> None:
        self.tables.setdefault(table.digest, table)

    async def snapshot(self, snapshot_id: str) -> SnapshotRow | None:
        return self.snapshots.get(snapshot_id)

    async def add_snapshot(self, snapshot: SnapshotRow) -> None:
        self.snapshots.setdefault(snapshot.snapshot_id, snapshot)

    async def add_rebuilt_record_sets(self, tables: Sequence[TableRecord]) -> None:
        for table in tables:
            self.tables[table.digest] = table

    async def add_rebuilt_snapshots(self, snapshots: Sequence[SnapshotRow]) -> None:
        for snapshot in snapshots:
            self.snapshots[snapshot.snapshot_id] = snapshot


@pytest.mark.anyio
async def test_a_catalog_s_snapshot_rows_are_used_through_their_port() -> None:
    """A record set's row keeps its first name; a snapshot's rows are added at once."""
    rows: SnapshotCatalog = _SnapshotRows()
    first = _table()
    await rows.add_record_set(first)
    await rows.add_record_set(_table(name="demo.notes"))
    assert await rows.record_set(RAW) == first
    assert await rows.record_set(ROOT) is None
    snapshot = SnapshotRow(snapshot_id=CONTENT, record_sets=frozenset({RAW}))
    await rows.add_snapshot(snapshot)
    assert await rows.snapshot(CONTENT) == snapshot
    assert await rows.snapshot(RAW) is None
    await rows.add_rebuilt_record_sets([_table(digest=ROOT)])
    await rows.add_rebuilt_snapshots(
        [SnapshotRow(snapshot_id=RAW, record_sets=frozenset())]
    )
    assert await rows.record_set(ROOT) == _table(digest=ROOT)
    assert await rows.snapshot(RAW) == SnapshotRow(
        snapshot_id=RAW, record_sets=frozenset()
    )


_Held = dict[str, tuple[TableRecord, list[pa.RecordBatch]]]


class _Writer:
    """The writing of one table in memory, as the port asks."""

    def __init__(self, name: str, description: Schema, tables: _Held) -> None:
        self.name = name
        self.description = description
        self.tables = tables
        self.batches: list[pa.RecordBatch] = []

    async def add(self, batch: pa.RecordBatch) -> None:
        self.batches.append(batch)

    async def finish(self) -> TableRecord:
        records = sum(batch.num_rows for batch in self.batches)
        record = _table(name=self.name, records=records)
        self.tables[record.digest] = (record, self.batches)
        return record


class _Tables:
    """A table store in memory, as the port asks, holding the tables it finished."""

    def __init__(self) -> None:
        self.tables: _Held = {}

    @asynccontextmanager
    async def open_table(
        self, name: str, description: Schema
    ) -> AsyncGenerator[TableWriter]:
        # Only `finish` keeps a table, so leaving the context without it
        # leaves nothing behind.
        yield _Writer(name, description, self.tables)

    async def has_table(self, digest: str) -> bool:
        return digest in self.tables

    async def read_table(self, digest: str) -> AsyncGenerator[pa.RecordBatch]:
        for batch in self.tables[digest][1]:
            yield batch

    async def verify_table(
        self, digest: str, *, expected: TableRecord | None = None
    ) -> TableRecord | None:
        if digest not in self.tables:
            return None
        record = self.tables[digest][0]
        if expected is not None and expected.root_sha256 != record.root_sha256:
            msg = f"the record set {expected.name} has another data root"
            raise IndexLockMismatchError(msg)
        return record


@pytest.mark.anyio
async def test_a_table_store_is_used_through_its_port() -> None:
    """Rows go in by batches and come back in batches; a table is verified by digest."""
    tables: TableStore = _Tables()
    batch = pa.record_batch({"_id": ["demo.item:a", "demo.item:b"]})
    description = _declaration().description
    async with tables.open_table("demo.items", description) as writer:
        await writer.add(batch)
    assert not await tables.has_table(RAW)
    async with tables.open_table("demo.items", description) as writer:
        await writer.add(batch)
        assert await writer.finish() == _table()
    assert await tables.has_table(RAW)
    assert not await tables.has_table(ROOT)
    assert [read async for read in tables.read_table(RAW)] == [batch]
    assert await tables.verify_table(RAW) == _table()
    assert await tables.verify_table(RAW, expected=_table()) == _table()
    assert await tables.verify_table(ROOT) is None
    with raises_exactly(
        IndexLockMismatchError, "the record set demo.items has another data root"
    ):
        await tables.verify_table(RAW, expected=_table(root_sha256=LICENSE_ROOT))


# The adapter protocol.


def test_a_resolution_holds_releases_and_a_state_marker() -> None:
    """A rolling source has no releases; the marker is optional either way."""
    release = Release(release="2026-12-01", date="2026-12-01")
    assert Resolution(releases=None).upstream_state is None
    assert Resolution(releases=(), upstream_state=" ").releases == ()
    made = Resolution(releases=(release,), upstream_state='W/"etag 1"')
    assert made.releases == (release,)
    long = Resolution(releases=None, upstream_state="x" * 255)
    assert long.upstream_state == "x" * 255


def test_a_resolution_shows_no_state_marker() -> None:
    """The marker may be an ETag, so its `repr` says only whether it has one."""
    release = Release(release="2026-12-01", date="2026-12-01")
    assert repr(Resolution(releases=None)) == "Resolution(rolling, no state marker)"
    made = Resolution(releases=(release, release), upstream_state='W/"s3cret"')
    assert repr(made) == "Resolution(releases 2, a state marker)"
    assert "s3cret" not in str(made)
    assert repr(Resolution(releases=())) == "Resolution(releases 0, no state marker)"


@pytest.mark.parametrize(
    "releases",
    [
        untyped([Release(release="1", date="2026-12-01")]),
        untyped(({"release": "1", "date": "2026-12-01"},)),
        untyped("1"),
    ],
)
def test_a_resolution_s_releases_are_a_tuple_of_releases(
    releases: tuple[Release, ...],
) -> None:
    """A list, or a plain mapping in place of a release, is refused."""
    with raises_exactly(
        PluginInvalidError, "a resolution's releases are None or a tuple of Release"
    ):
        Resolution(releases=releases)


@pytest.mark.parametrize("marker", ["", "x" * 256, "a\nb", "é", "\x7f", untyped(1)])
def test_a_state_marker_is_printable_ascii(marker: str) -> None:
    """1 to 255 printable ASCII characters, spaces included, as a lock records it."""
    with raises_exactly(
        PluginInvalidError,
        "an upstream state marker is None or 1 to 255 printable ASCII characters,"
        " spaces included",
    ):
        Resolution(releases=None, upstream_state=marker)


class _Context:
    """An adapter's context in memory, as the port asks, that stores nothing."""

    def __init__(self, transport: Transport, clock: Clock) -> None:
        self._transport = transport
        self._clock = clock
        self.reads: list[PlannedRequest | str] = []

    @property
    def transport(self) -> Transport:
        return self._transport

    @property
    def clock(self) -> Clock:
        return self._clock

    async def read_blob(self, raw_sha256: str) -> AsyncGenerator[bytes]:
        assert raw_sha256 == RAW
        yield b"\x1f\x8b"

    async def read_api(
        self,
        request: PlannedRequest | str,
        *,
        body: bytes | None = None,
        content_type: str | None = None,
    ) -> Retrieved:
        _ = (body, content_type)
        self.reads.append(request)
        return Retrieved(
            request=request if isinstance(request, PlannedRequest) else None,
            shown_url="https://data.rcsb.org/x",
            raw_sha256=RAW,
            content_sha256=RAW,
            size=2,
            content_encoding=ContentEncoding.IDENTITY,
            body=b"{}",
        )

    async def download(self, request: PlannedRequest) -> Retrieved:
        self.reads.append(request)
        return Retrieved(
            request=request,
            shown_url="https://data.rcsb.org/x.gz",
            raw_sha256=RAW,
            content_sha256=CONTENT,
            size=2,
            content_encoding=ContentEncoding.IDENTITY,
            body=None,
        )


class _Clock:
    """A clock that never moves."""

    def monotonic(self) -> float:
        return 0.0

    def wall(self) -> datetime:
        return CREATED

    async def wait_until(self, when: float) -> None:
        del when


class _Adapter:
    """An adapter, as the protocol asks, whose class attributes declare it."""

    id = "demo"
    hosts = ("https://data.rcsb.org",)
    normalize_version = 1
    record_sets: Mapping[str, RecordSetDeclaration] = {
        "demo.items": _declaration(),
    }
    selection: SelectionRule | None = _rule()
    ceilings = Ceilings(max_requests={"https://data.rcsb.org": 2}, max_bytes=10)

    async def resolve(
        self, context: AdapterContext, source: NormalizedSource
    ) -> Resolution:
        await context.read_api(f"https://data.rcsb.org/releases/{source.id}")
        return Resolution(releases=None, upstream_state="listed")

    async def plan(
        self, context: AdapterContext, source: NormalizedSource, pin: Pin
    ) -> Plan:
        del context, source
        assert pin.kind == "rolling"
        requests = (
            PlannedRequest(
                url="https://data.rcsb.org/x",
                response_class=ResponseClass.API,
                normalized=False,
            ),
            PlannedRequest(
                url="https://data.rcsb.org/x.gz",
                response_class=ResponseClass.FILE,
                normalized=True,
                size=2,
                artifact="x.gz",
            ),
        )
        return Plan(requests=requests, missing={"zzzz": "removed"})

    async def fetch(self, context: AdapterContext, plan: Plan) -> tuple[Retrieved, ...]:
        found: list[Retrieved] = []
        for planned in plan.requests:
            if planned.response_class is ResponseClass.API:
                found.append(await context.read_api(planned))
            else:
                found.append(await context.download(planned))
        return tuple(found)

    async def normalize(
        self,
        context: AdapterContext,
        source: NormalizedSource,
        retrieved: Retrieved,
    ) -> AsyncIterator[tuple[str, pa.RecordBatch]]:
        del source
        data = b"".join(
            [chunk async for chunk in context.read_blob(retrieved.raw_sha256)]
        )
        yield "demo.items", pa.record_batch({"_id": [f"demo.item:{len(data)}"]})


@pytest.mark.anyio
async def test_an_adapter_works_through_its_context() -> None:
    """The four methods, each with the context first, as the protocol asks."""
    implementation = _Context(_OneResponse(), _Clock())
    context: AdapterContext = implementation
    adapter: SourceAdapter = _Adapter()
    assert check_declarations(_Adapter).id == adapter.id
    source = NormalizedSource(
        id="demo",
        as_of=None,
        release=None,
        ids=("ab12",),
        record_sets=("items",),
        window=None,
        options=freeze_object({}),
    )
    resolution = await adapter.resolve(context, source)
    assert resolution == Resolution(releases=None, upstream_state="listed")
    plan = await adapter.plan(
        context, source, Pin(kind="rolling", as_of=None, release=None)
    )
    retrieved = await adapter.fetch(context, plan)
    assert [item.request for item in retrieved] == list(plan.requests)
    assert [item.body for item in retrieved] == [b"{}", None]
    assert implementation.reads == [
        "https://data.rcsb.org/releases/demo",
        *plan.requests,
    ]
    batches = [pair async for pair in adapter.normalize(context, source, retrieved[1])]
    assert [(name, batch.to_pydict()) for name, batch in batches] == [
        ("demo.items", {"_id": ["demo.item:2"]})
    ]
    assert context.clock.wall() == CREATED
    assert context.transport is implementation.transport
