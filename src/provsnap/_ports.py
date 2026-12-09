# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The ports through which provsnap reaches the outside world, and their types.

ADR 0008, A Pure Core Behind Six Ports, puts every effect behind a typed
port, and this module holds all six with the plain types they exchange.
`Transport` and `Clock` are the network edge's. `BlobStore`, `TableStore`,
and `Catalog` are the store's, with `SnapshotCatalog` for the catalog's rows
of record sets and snapshots. `SourceAdapter` is a source's, with the
`AdapterContext` that an adapter works through (ADR 0031). Nothing here names the HTTP
library or SQLite: no type, exception, or constant of `httpx2` or `sqlite3`
crosses a port (ADR 0032), a transport reports every failure as one of the
errors of `provsnap._net.errors`, and the store as one of
`provsnap._store.errors`.

The values that an adapter exchanges are checked by the pure core, which may
not import this module, so they are defined in `provsnap._core.adapters`.
This module exports the same objects again, `ResponseClass` and
`ContentEncoding` among them, whose members the network edge and the store
compare by identity.

ADR 0066 keeps this module to the six ports: the sink that receives the
network's events is a plain callable, `provsnap._net.events.EventSink`, and
not a port. The store's disk seam, `provsnap._store.disk`, is internal to
the store and no port either.

The blob store hands the download of `provsnap._net.download` its sink and
takes back what the download returned. The download imports this module,
so a plain import would close a cycle: this module names `DownloadSink`,
`FileHead`, and `Downloaded` for type checking only, in annotations written
as strings.
"""

import math
import re
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol, override

import pyarrow as pa

from provsnap._core.adapters import (
    AdapterDeclarations,
    Ceilings,
    ColumnRole,
    ContentEncoding,
    Inputs,
    MissingReason,
    Plan,
    PlannedRequest,
    RecordSetDeclaration,
    ResponseClass,
    Retrieved,
    SelectionPart,
    SelectionRule,
    Tier,
)
from provsnap._core.canonical import MAX_INTEGER, is_digest_string
from provsnap._core.errors import InternalError, PluginInvalidError
from provsnap._core.lock import UPSTREAM_STATE_PATTERN
from provsnap._core.model import RECORD_SET_NAME_PATTERN
from provsnap._core.recipe import NormalizedSource, Release
from provsnap._core.schema import Schema
from provsnap._core.selection import Pin
from provsnap._net.policy import GroupPolicy
from provsnap._net.urls import (
    SCHEME,
    ParsedUrl,
    UrlOrigin,
    origin_from_text,
    redact_url,
)

if TYPE_CHECKING:
    from provsnap._net.download import Downloaded, DownloadSink, FileHead

__all__ = [
    "CALLER_HEADERS",
    "MAX_ATTEMPTS",
    "RESERVED_HEADERS",
    "AdapterContext",
    "AdapterDeclarations",
    "BlobRecord",
    "BlobStore",
    "Catalog",
    "Ceilings",
    "Clock",
    "ColumnRole",
    "ContentEncoding",
    "Credential",
    "Headers",
    "Inputs",
    "Method",
    "MissingReason",
    "NotModified",
    "PartialRow",
    "Plan",
    "PlannedRequest",
    "Promoted",
    "RecordSetDeclaration",
    "Request",
    "Resolution",
    "Response",
    "ResponseClass",
    "Retrieved",
    "RevalidationRow",
    "SelectionPart",
    "SelectionRule",
    "SnapshotCatalog",
    "SnapshotRow",
    "SourceAdapter",
    "StoreDownload",
    "TableRecord",
    "TableStore",
    "TableWriter",
    "Tier",
    "Transport",
]

MAX_ATTEMPTS = 5
"""The most attempts that one call may make, retries included (ADR 0033)."""

CALLER_HEADERS = frozenset(
    {"accept", "content-type", "if-none-match", "if-range", "range"}
)
"""The headers, in lowercase, that a request's caller may set.

The transport sets every other header itself, the identifying header of
ADR 0034 and `Accept-Encoding` among them, and no caller can set `Cookie`
(ADR 0032).
"""

RESERVED_HEADERS = frozenset(
    {
        "accept-encoding",
        "connection",
        "content-length",
        "cookie",
        "host",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)
"""Headers, in lowercase, that a credential may not be sent as, because the
HTTP library writes them or no caller may.

The transport also refuses a credential on any header that it sets itself,
the identifying header of ADR 0034 among them, so this list leaves that
header's name to the one module that writes it.
"""

_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
# RFC 9110 section 5.5: a field value is empty, or starts and ends with a
# visible character or obs-text, with spaces and tabs only between.
_FIELD_VALUE = re.compile(
    r"(?:[\x21-\x7e\x80-\xff](?:[\t\x20-\x7e\x80-\xff]*[\x21-\x7e\x80-\xff])?)?"
)
_MIN_STATUS = 100
_MAX_STATUS = 599
_RECORD_SET_NAME = re.compile(RECORD_SET_NAME_PATTERN, re.ASCII)
_UPSTREAM_STATE = re.compile(UPSTREAM_STATE_PATTERN, re.ASCII)


def _shown(value: object) -> str:
    # A misuse message shows an integer it refused, and only the type of
    # anything else, whose text no rule has checked.
    if type(value) is int:
        return repr(value)
    return f"a {type(value).__name__}"


class Method(StrEnum):
    """The HTTP methods that provsnap sends."""

    GET = "GET"
    HEAD = "HEAD"
    POST = "POST"


class Headers:
    """Header fields in their order, looked up without regard to case.

    Repeated fields are kept, each with its own value. The object cannot be
    changed once it is made. Its `repr` shows the names only, because a value,
    such as a `Location` or a `Set-Cookie`, may hold a secret.
    """

    __slots__ = ("_fields",)

    def __init__(self, fields: Iterable[tuple[str, str]] = ()) -> None:
        """Make the header fields.

        Args:
            fields: Each field's name and value, in order.
        """
        self._fields = tuple((name, value) for name, value in fields)

    def get(self, name: str) -> str | None:
        """Return a field's value, with repeated values joined by `, `.

        RFC 9110 section 5.3 joins repeated fields that way. A caller that must
        tell one field from several, as for `Location` or `Content-Length`,
        uses `get_all`.

        Args:
            name: The field's name, in any case.

        Returns:
            The value, or `None` if the field is absent.
        """
        values = self.get_all(name)
        if not values:
            return None
        return ", ".join(values)

    def get_all(self, name: str) -> tuple[str, ...]:
        """Return each value of a field, in order.

        Args:
            name: The field's name, in any case.

        Returns:
            The values, which are none if the field is absent.
        """
        key = name.lower()
        return tuple(
            value for field_name, value in self._fields if field_name.lower() == key
        )

    def __contains__(self, name: object) -> bool:
        """Say whether a field is present.

        Args:
            name: The field's name, in any case.

        Returns:
            Whether at least one field has that name.
        """
        return isinstance(name, str) and bool(self.get_all(name))

    def __iter__(self) -> Iterator[tuple[str, str]]:
        """Iterate over the fields, as names and values, in order.

        Returns:
            The iterator.
        """
        return iter(self._fields)

    def __len__(self) -> int:
        """Count the fields, repeats included.

        Returns:
            The count.
        """
        return len(self._fields)

    @override
    def __eq__(self, other: object) -> bool:
        """Compare the fields in order, with names compared without regard to case.

        Args:
            other: Anything.

        Returns:
            Whether `other` holds the same fields in the same order.
        """
        return isinstance(other, Headers) and self._folded() == other._folded()

    @override
    def __hash__(self) -> int:
        """Hash the fields as `__eq__` compares them.

        Returns:
            The hash.
        """
        return hash(self._folded())

    @override
    def __repr__(self) -> str:
        """Show the field names only.

        Returns:
            The class name and the names, in order.
        """
        return f"Headers({[name for name, _ in self._fields]!r})"

    def _folded(self) -> tuple[tuple[str, str], ...]:
        return tuple((name.lower(), value) for name, value in self._fields)


@dataclass(frozen=True, slots=True)
class Credential:
    """A secret bound to one origin and one header name.

    The polite client sends it only on a request to its own origin, a
    redirect hop included, and never across origins. Its `repr` and `str`
    show the origin and the header name, never the secret.

    Attributes:
        origin: The only origin that may receive the secret.
        header: The name of the header that carries it, such as `X-Api-Key`.
        secret: The value of that header.
    """

    origin: UrlOrigin
    header: str
    secret: str = field(repr=False)

    def __post_init__(self) -> None:
        """Check the header name and the secret.

        Raises:
            InternalError: If the header name is not an HTTP token, names a
                header that the caller or the transport sets, or the secret is
                empty or holds a character that a header value may not.
        """
        if type(self.header) is not str or _TOKEN.fullmatch(self.header) is None:
            msg = "a credential's header name must be an HTTP token"
            raise InternalError(msg)
        if self.header.lower() in RESERVED_HEADERS | CALLER_HEADERS:
            msg = f"a credential may not be sent as the {self.header} header"
            raise InternalError(msg)
        if (
            type(self.secret) is not str
            or not self.secret
            or _FIELD_VALUE.fullmatch(self.secret) is None
        ):
            msg = "a credential's secret must be a header value that is not empty"
            raise InternalError(msg)


@dataclass(frozen=True, slots=True, kw_only=True)
class Request:
    """One request that a caller asks a transport to send.

    Attributes:
        method: GET, HEAD, or POST.
        url: The URL as the caller states it. The transport and the polite
            client parse it with `provsnap._net.urls.parse_url` and send the
            URL built from its parts.
        response_class: Whether the response is an API response or a file.
        reads_only: For a POST, whether it only reads, so that it may be
            retried, as for PUG-REST and GraphQL queries (ADR 0033). GET and
            HEAD always read only, and leave this `False`.
        headers: The few headers a caller may set; see `CALLER_HEADERS`.
        body: The body of a POST, or `None`.
        credential: A secret to send to the credential's own origin, or
            `None`.
        attempts_left: How many attempts the call may still use, from 1 to
            `MAX_ATTEMPTS`. A caller that repeats a call passes on what the
            earlier one left, so that one call never gets more than five.
        deadline: The call's overall deadline, in seconds counted from its
            admission, which the polite client applies (ADR 0064), or `None`.
            Without one, an `api` request takes its policy's default, and a
            `file` request is refused by the client, since a download's
            caller must pass its own. A transport ignores it.
        origins: The origins that the request may reach, its redirect hops
            included, each one that the client is bound to; or `None`, for
            every origin of the client. An adapter's context names the
            adapter's hosts, so that no redirect takes the adapter to the
            host of another adapter through the client they share
            (ADR 0032).
    """

    method: Method
    url: str
    response_class: ResponseClass
    reads_only: bool = False
    headers: Headers = field(default_factory=Headers)
    body: bytes | None = None
    credential: Credential | None = None
    attempts_left: int = MAX_ATTEMPTS
    deadline: float | None = None
    origins: frozenset[UrlOrigin] | None = None

    def __post_init__(self) -> None:
        """Check what the fields must agree on.

        Raises:
            InternalError: If a GET or HEAD carries a body or is marked as one
                that only reads. Also, if a header is one the caller may not
                set, is set twice, or holds a character that a header value
                may not. And if the attempts are not from 1 to `MAX_ATTEMPTS`,
                or a deadline is given that is not a positive, finite number.
                Or if origins are given that are not a `frozenset` of one
                `UrlOrigin` or more.
        """
        if type(self.method) is not Method:
            msg = "a request's method must be a Method"
            raise InternalError(msg)
        if self.method is not Method.POST and self.body is not None:
            msg = f"a {self.method} request carries no body"
            raise InternalError(msg)
        if self.method is not Method.POST and self.reads_only:
            msg = f"a {self.method} request is not marked as one that only reads"
            raise InternalError(msg)
        _check_caller_headers(self.headers)
        if (
            type(self.attempts_left) is not int
            or not 1 <= self.attempts_left <= MAX_ATTEMPTS
        ):
            msg = (
                f"a request may use from 1 to {MAX_ATTEMPTS} attempts, not"
                f" {_shown(self.attempts_left)}"
            )
            raise InternalError(msg)
        if self.deadline is not None and not (
            type(self.deadline) in {int, float}
            and math.isfinite(self.deadline)
            and self.deadline > 0
        ):
            msg = "a request's deadline must be a positive, finite number of seconds"
            raise InternalError(msg)
        if self.origins is not None and (
            type(self.origins) is not frozenset
            or not self.origins
            or any(type(origin) is not UrlOrigin for origin in self.origins)
        ):
            msg = "a request's origins are a frozenset of one UrlOrigin or more"
            raise InternalError(msg)

    @override
    def __repr__(self) -> str:
        """Show the request with its URL in redacted form and no body bytes.

        Returns:
            The method, the redacted URL, the response class, and the size of
            the body.
        """
        size = "no body" if self.body is None else f"{len(self.body)} bytes of body"
        return (
            f"Request({self.method} {redact_url(self.url)!r}, {self.response_class},"
            f" {size})"
        )


def _check_caller_headers(headers: Headers) -> None:
    # A caller's headers: tokens, each one that a caller may set, each once,
    # and each with a value that a header may hold. A message names a header
    # only once its name is known to be a token.
    seen: set[str] = set()
    for name, value in headers:
        if type(name) is not str or _TOKEN.fullmatch(name) is None:
            msg = "a request sets a header whose name is not an HTTP token"
            raise InternalError(msg)
        key = name.lower()
        if key not in CALLER_HEADERS:
            msg = f"a caller may not set the {name} header"
            raise InternalError(msg)
        if key in seen:
            msg = f"a request sets the {name} header twice"
            raise InternalError(msg)
        if type(value) is not str or _FIELD_VALUE.fullmatch(value) is None:
            msg = f"the {name} header holds a character that a header value may not"
            raise InternalError(msg)
        seen.add(key)


@dataclass(frozen=True, slots=True, kw_only=True, eq=False)
class Response:
    """The response to one request, while its context is open.

    The body is the bytes as served, never decoded, and the response is
    closed when the context that `Transport.send` returned exits. Its `repr`
    shows the final URL in redacted form only, and no header value.

    Attributes:
        status: The status code, from 100 to 599.
        headers: The header fields as served.
        content_encoding: The content encoding as served.
        body: An iterator over the body's bytes, as served.
        attempts_used: How many attempts the call used, this one included.
        url: The final URL, the one that answered, as the canonical text that
            `provsnap._net.urls.parse_url` gives: a transport's is the URL it
            sent, and the polite client's the URL of the last redirect hop it
            followed. A download resumes only where its file began.
    """

    status: int
    headers: Headers
    content_encoding: ContentEncoding
    body: AsyncIterator[bytes]
    attempts_used: int
    url: str

    def __post_init__(self) -> None:
        """Check the status, the attempts, and the URL.

        Raises:
            InternalError: If the status is not from 100 to 599, the attempts
                are not from 1 to `MAX_ATTEMPTS`, or the URL is not the
                canonical text of a URL that `parse_url` gives.
        """
        if (
            type(self.status) is not int
            or not _MIN_STATUS <= self.status <= _MAX_STATUS
        ):
            msg = f"a response's status is from 100 to 599, not {_shown(self.status)}"
            raise InternalError(msg)
        if (
            type(self.attempts_used) is not int
            or not 1 <= self.attempts_used <= MAX_ATTEMPTS
        ):
            msg = (
                f"a response used from 1 to {MAX_ATTEMPTS} attempts, not"
                f" {_shown(self.attempts_used)}"
            )
            raise InternalError(msg)
        if not _is_canonical_url(self.url):
            msg = "a response's URL must be the canonical text that parse_url gives"
            raise InternalError(msg)

    @override
    def __repr__(self) -> str:
        """Show the response with its URL in redacted form and no header value.

        Returns:
            The status, the redacted URL, the content encoding, and the
            attempts used.
        """
        return (
            f"Response({self.status} {redact_url(self.url)!r},"
            f" {self.content_encoding}, attempts_used={self.attempts_used})"
        )


def _is_canonical_url(text: object) -> bool:
    # The text of a parsed URL is an origin's text, then the path and query in
    # the canonical form that `ParsedUrl` holds, so the text is canonical when
    # it splits into those parts and joins back into itself.
    if type(text) is not str:
        return False
    authority, slash, target = text.removeprefix(f"{SCHEME}://").partition("/")
    origin = origin_from_text(f"{SCHEME}://{authority}")
    if origin is None or not slash:
        return False
    path, _, query = f"/{target}".partition("?")
    try:
        parsed = ParsedUrl(origin, path, query)
    except InternalError:
        return False
    return parsed.text == text


class Transport(Protocol):
    """The port through which provsnap sends one request to one origin.

    A transport sends exactly the request it is given: it follows no
    redirect, retries nothing, waits for nothing, and decodes nothing. It
    refuses, before it connects, a URL that breaks the URL rules or names an
    origin it was not built for. Every failure is one of the typed errors of
    `provsnap._net.errors`, and none is an exception of the HTTP library.

    `provsnap._net.transport` implements it with the HTTP library, the polite
    client wraps any transport and is one itself, and the tests have an
    in-memory fake.
    """

    def send(self, request: Request) -> AbstractAsyncContextManager[Response]:
        """Send one request.

        The context's exit shields and bounds its own close, so the
        connection is released even when the caller was canceled (ADR 0009).

        A transport's context holds no cancel scope across its `yield`, so a
        caller may exit it inside a scope of its own, as the polite client
        does when it closes an exchange. The polite client's context does
        hold one, for the call's deadline, from the response's head to the
        exit. Its callers must therefore exit it in the scope nesting they
        entered it in, and open no scope around the exit. Either way, the exit
        shields and bounds its own close.

        Args:
            request: The request.

        Returns:
            A context that yields the response once its head has arrived,
            and closes the response, releasing its connection, when it exits.
        """
        ...


class Clock(Protocol):
    """The port through which provsnap reads the time and waits.

    The limiter, the retry loop, a pause, and the wait for a busy host lock
    read the time and wait only through it, so that a test can run them on
    virtual time. Socket timeouts and overall deadlines run on the event
    loop's own time instead, which no test replaces.
    """

    def monotonic(self) -> float:
        """Return the monotonic time, in seconds from an arbitrary start.

        Returns:
            The time, which never decreases.
        """
        ...

    def wall(self) -> datetime:
        """Return the wall-clock time.

        Returns:
            The time, in UTC, as an aware `datetime`.
        """
        ...

    async def wait_until(self, when: float) -> None:
        """Wait until the monotonic time is at least `when`.

        A time that has passed needs no time to pass. Every wait is a
        checkpoint, at which it can be canceled.

        Args:
            when: A monotonic time, in seconds.
        """
        ...


def _check_digest(value: object, what: str) -> None:
    # A digest string as "SHA-256 and Digest Strings" in the lock
    # specification writes one; the message does not echo what was given.
    if not is_digest_string(value):
        msg = f"{what} must be a digest string"
        raise InternalError(msg)


def _check_size(value: object, what: str) -> None:
    if type(value) is not int or value < 0:
        msg = f"{what} is a whole number of bytes, zero or more"
        raise InternalError(msg)


def _check_validator(value: object, what: str) -> None:
    if value is not None and type(value) is not str:
        msg = f"{what} is text or None"
        raise InternalError(msg)


@dataclass(frozen=True, slots=True, kw_only=True)
class BlobRecord:
    """One raw file that the store holds, as the catalog indexes it.

    Attributes:
        raw_sha256: The digest of the file's bytes as served, which names the
            blob, as a digest string ("Artifacts" in the lock specification).
        size: The file's size in bytes.
        content_sha256: The digest of the file's content, its bytes with one
            layer of gzip removed, as a digest string.
    """

    raw_sha256: str
    size: int
    content_sha256: str

    def __post_init__(self) -> None:
        """Check the digests and the size.

        Raises:
            InternalError: If a digest is not a digest string, or the size is
                not a whole number of bytes.
        """
        _check_digest(self.raw_sha256, "a blob's raw_sha256")
        _check_size(self.size, "a blob's size")
        _check_digest(self.content_sha256, "a blob's content_sha256")


@dataclass(frozen=True, slots=True, kw_only=True)
class Promoted:
    """A blob that the store holds after it stored a file, and whether it healed one.

    Attributes:
        blob: The blob's record.
        healed: Whether a file that failed its check sat under the blob's
            name, and the file just stored replaced it, so that a caller can
            report it.
    """

    blob: BlobRecord
    healed: bool

    def __post_init__(self) -> None:
        """Check the fields.

        Raises:
            InternalError: If the blob is not a `BlobRecord`, or `healed` is
                not a `bool`.
        """
        if type(self.blob) is not BlobRecord:
            msg = "a promotion's blob is a BlobRecord"
            raise InternalError(msg)
        if type(self.healed) is not bool:
            msg = "a promotion's healed flag is a bool"
            raise InternalError(msg)


@dataclass(frozen=True, slots=True, kw_only=True)
class NotModified:
    """The answer "not modified" to a download that revalidated a stored file.

    A download that sent `If-None-Match` returns it for a 304 that states
    the ETag it sent, having written no byte, so the store uses the blob
    that it keeps for the request. Its `repr` hides the value of the ETag, which
    is a header value as served.

    Attributes:
        etag: The ETag that the 304 stated, which is the one that was sent.
        attempts: How many attempts the download sent in all, as
            `Downloaded.attempts` counts them.
    """

    etag: str
    attempts: int

    def __post_init__(self) -> None:
        """Check the fields.

        Raises:
            InternalError: If the ETag is not text, or the attempts are not a
                whole number from 1.
        """
        if type(self.etag) is not str:
            msg = "the ETag of a 304 is text"
            raise InternalError(msg)
        if type(self.attempts) is not int or self.attempts < 1:
            msg = "a download that was not modified sent one attempt or more"
            raise InternalError(msg)

    @override
    def __repr__(self) -> str:
        """Show the attempts, without the value of the ETag.

        Returns:
            The class name and the attempts.
        """
        return f"NotModified({self.attempts} attempts)"


@dataclass(frozen=True, slots=True, kw_only=True)
class PartialRow:
    """The catalog's row of one partial file, which a later run may resume.

    No field holds a URL: the request's URL and the URL that answered are
    each kept as the SHA-256 of the URL's canonical text, which is all that
    a resume compares. Its `repr` hides the validators' values, which are
    header values as served.

    Attributes:
        name: The temporary file's name in `tmp/`, which keys the row.
        request_key: The digest string of the request URL's canonical text.
        length: The file's length in bytes, as the response that began it
            declared it.
        etag: That response's ETag as served, or `None`.
        last_modified: That response's `Last-Modified` as served, or `None`.
        final_url_key: The digest string of the canonical text of the URL that
            answered, after any redirect.
        created: When the partial was made, as an aware `datetime`.
    """

    name: str
    request_key: str
    length: int
    etag: str | None
    last_modified: str | None
    final_url_key: str
    created: datetime

    def __post_init__(self) -> None:
        """Check the fields.

        Raises:
            InternalError: If the name is not text, a key is not a digest
                string, the length is not a whole number of bytes, a validator
                is neither text nor `None`, or the time is not an aware
                `datetime`.
        """
        if type(self.name) is not str:
            msg = "a partial's name is text"
            raise InternalError(msg)
        _check_digest(self.request_key, "a partial's request key")
        _check_size(self.length, "a partial's length")
        _check_validator(self.etag, "a partial's ETag")
        _check_validator(self.last_modified, "a partial's Last-Modified")
        _check_digest(self.final_url_key, "a partial's final URL key")
        if not isinstance(self.created, datetime) or self.created.utcoffset() is None:
            msg = "a partial's time of creation is an aware datetime"
            raise InternalError(msg)

    @override
    def __repr__(self) -> str:
        """Show the row without its validators' values.

        Returns:
            The class name, the name, the request key, the length, and the
            names of the validators that the row has.
        """
        validators = (("ETag", self.etag), ("Last-Modified", self.last_modified))
        present = [name for name, value in validators if value is not None]
        return (
            f"PartialRow({self.name}, request {self.request_key}, {self.length}"
            f" bytes, validators {present!r})"
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class RevalidationRow:
    """The catalog's row that lets a later run revalidate a stored file.

    Its `repr` hides the value of the ETag, which is a header value as served.

    Attributes:
        request_key: The digest string of the request URL's canonical text,
            which keys the row.
        raw_sha256: The digest string of the blob that the request fetched.
        etag: The strong ETag that the file was served with, which a later
            request sends in `If-None-Match`.
    """

    request_key: str
    raw_sha256: str
    etag: str

    def __post_init__(self) -> None:
        """Check the fields.

        Raises:
            InternalError: If a digest is not a digest string, or the ETag is
                not text.
        """
        _check_digest(self.request_key, "a revalidation's request key")
        _check_digest(self.raw_sha256, "a revalidation's raw_sha256")
        if type(self.etag) is not str:
            msg = "a revalidation's ETag is text"
            raise InternalError(msg)

    @override
    def __repr__(self) -> str:
        """Show the row without the value of the ETag.

        Returns:
            The class name, the request key, and the blob's digest.
        """
        return f"RevalidationRow(request {self.request_key}, blob {self.raw_sha256})"


class StoreDownload(Protocol):
    """The download of one request, from the store's side, while it is open.

    `BlobStore.open_download` yields it. It holds the request's key, the
    sink that the download writes into, the head of a partial that the
    download may resume, and the ETag to revalidate with. It also ends the
    download in one of two ways, so that an answer is never matched with the
    download of another request. Its two methods are called only while its
    context is open, and at most one of them, once.
    """

    @property
    def request_key(self) -> str:
        """The digest string of the request URL's canonical text."""
        ...

    @property
    def sink(self) -> "DownloadSink":
        """The partial file that the download writes into."""
        ...

    @property
    def partial(self) -> "FileHead | None":
        """The head of the partial that the download may resume, or `None`.

        The download is given it as its `partial` argument.
        """
        ...

    @property
    def etag(self) -> str | None:
        """The strong ETag to send in `If-None-Match`, or `None`.

        It is set only when the request has a stored blob to revalidate and
        no partial to resume.
        """
        ...

    async def promote(self, downloaded: "Downloaded") -> Promoted:
        """Promote the partial file into the store, once the download returned.

        Args:
            downloaded: What the download returned for this request.

        Returns:
            The stored blob, and whether the promotion healed a blob.
        """
        ...

    async def take_stored(self, answer: NotModified) -> BlobRecord:
        """Take the stored blob, once the download answered "not modified".

        Args:
            answer: What the download returned for this request.

        Returns:
            The record of the blob that the request fetched before.
        """
        ...


class BlobStore(Protocol):
    """The port through which provsnap keeps raw files, each once, by its hash.

    Each operation does its disk work in worker threads, so a caller on the
    event loop awaits it (ADR 0009). No `sqlite3` type, exception, or
    constant crosses it, and every failure that it reports is one of the
    errors of `provsnap._store.errors`, or a data error that carries its
    origin.

    `provsnap._store.blobs` implements it over the store's files and its
    catalog, and the tests have an in-memory fake; both pass one contract
    suite (ADR 0008).
    """

    async def has_blob(self, raw_sha256: str) -> bool:
        """Say whether the store holds a blob, found by its raw digest.

        A regular file under the digest's name holds the blob when the
        catalog has no row for it, or when the file has its row's size. A
        file of another size is never trusted, so it is taken as absent, as
        a missing file is (ADR 0037). A link, a directory, or any other
        entry that is not a regular file under the name is refused: it is
        never followed, and never taken as absent.

        Args:
            raw_sha256: The digest string of the blob's bytes as served.

        Returns:
            `True` when the blob's file is a regular file, of its row's size
            when the catalog has a row for it; `False` when the file is
            missing or has another size than its row's.

        Raises:
            StoreUnusableError: If a link or any other entry that is not a
                regular file sits under the digest's name, or a directory on
                the way to it fails the store's checks.
        """
        ...

    async def find_blob(self, content_sha256: str) -> BlobRecord | None:
        """Find a blob by the digest of its content, through the catalog.

        Several blobs may share one content digest, as when one gzip file is
        packed twice. Of those whose files pass the check of `has_blob`, the
        one whose `raw_sha256` sorts first is returned, so the answer never
        depends on timing. A file that is missing, or has another size than
        its row's, is passed over.

        Args:
            content_sha256: The digest string of the blob's content.

        Returns:
            The blob's record, or `None` when no such blob is present.

        Raises:
            StoreUnusableError: If a link or any other entry that is not a
                regular file sits under the name of a blob that the catalog
                gives for the digest, or a directory on the way to it fails
                the store's checks.
        """
        ...

    def read_blob(self, raw_sha256: str) -> AsyncGenerator[bytes]:
        """Read a blob's bytes in chunks, hashing them as they are read.

        A blob is read only while it is whole. Its file must be a regular
        file, of its row's size when the catalog has a row for it. A caller
        reads a blob that a lookup found while its run holds the store, and
        nothing removes or changes a blob meanwhile. So a file that is missing,
        or of another size than its row's, is damaged storage, as a changed
        byte is: it raises `BlobMismatchError` before any chunk, with a
        message that says which. Once the last chunk has been read, bytes
        that do not hash to the blob's name raise `BlobMismatchError` too.

        Before either raises, the store deletes the blob's revalidation
        rows, so that the next run downloads the file whole; a file that
        remains stays in place until a promotion heals it. A caller must
        not treat what it derived from the chunks as valid until the
        generator has ended without an error, and a caller that stops early
        closes it, as `contextlib.aclosing` does.

        Args:
            raw_sha256: The digest string of the blob's bytes as served.

        Returns:
            The chunks, which hold the blob's bytes in order.

        Raises:
            BlobMismatchError: If the blob's file is missing, or has another
                size than its row's, before any chunk; or if the bytes do not
                hash to the blob's name, once the last chunk has been read.
                The message names the blob by its digest and says which.
            StoreUnusableError: If a link or any other entry that is not a
                regular file sits under the digest's name, or a directory on
                the way to it fails the store's checks.
        """
        ...

    async def put_body(
        self, body: bytes, content_encoding: ContentEncoding
    ) -> Promoted:
        """Store an API response's body from memory, as served.

        Args:
            body: The body's bytes as served, never decoded.
            content_encoding: The content encoding that it was served with,
                which the catalog records.

        Returns:
            The stored blob, and whether storing it healed a blob.
        """
        ...

    async def preflight(self, total: int) -> None:
        """Check, before a run's first request, that the disk has room for it.

        Args:
            total: The bytes that the run declares it needs: the sum of its
                files' declared lengths and unpacked sizes.
        """
        ...

    def open_download(
        self, url: ParsedUrl, *, policy: GroupPolicy, unpacked: int = 0
    ) -> AbstractAsyncContextManager[StoreDownload]:
        """Open the download of one request's file.

        The context finds a partial of the request that it may resume, or
        makes a new one, and holds the partial from its opening to its
        promotion or its removal.

        Args:
            url: The request's URL, as `provsnap._net.urls.parse_url` gives
                it.
            policy: The policy of the request's limit group, the one that the
                download is given. The store reads only the resume rule of
                the URL's host from it, which decides whether a partial is
                kept, when a run ends by an error or an interrupt, for a
                later run to resume.
            unpacked: The bytes that the file will take once unpacked, as its
                caller declares them, which each check of free space adds to
                the file's length; zero when nothing is unpacked.

        Returns:
            A context that yields the store's side of the download.

        Raises:
            InternalError: If the URL's origin is not among the hosts of
                `policy`, which is misuse by the caller.
        """
        ...


class Catalog(Protocol):
    """The port through which provsnap reads and writes the store's index.

    The catalog is an index over the files and nothing more (ADR 0037): the
    store writes a file before its row, and believes a row only after the
    file agrees with it. Each operation is one short transaction in a worker
    thread, so a caller on the event loop awaits it (ADR 0009). No `sqlite3`
    type, exception, or constant crosses it.

    `provsnap._store.catalog` implements it over SQLite.
    """

    async def blob(self, raw_sha256: str) -> BlobRecord | None:
        """Read a blob's row by its raw digest.

        Args:
            raw_sha256: The digest string of the blob's bytes as served.

        Returns:
            The row, or `None` when there is none.
        """
        ...

    async def blobs_with_content(self, content_sha256: str) -> tuple[BlobRecord, ...]:
        """Read the rows of every blob whose content has one digest.

        Args:
            content_sha256: The digest string of the content.

        Returns:
            The rows, sorted by `raw_sha256`.
        """
        ...

    async def encodings(self, raw_sha256: str) -> frozenset[ContentEncoding]:
        """Read the content encodings that a blob was served with.

        Args:
            raw_sha256: The digest string of the blob's bytes as served.

        Returns:
            Each encoding recorded for the blob, none when it has none.
        """
        ...

    async def add_blob(
        self,
        blob: BlobRecord,
        encoding: ContentEncoding,
        *,
        revalidation: RevalidationRow | None = None,
        partial: str | None = None,
    ) -> None:
        """Record a blob whose file is in place, in one transaction.

        The blob's row is added unless it exists. An existing row equal to
        the record is left as it is, so that two promotions of one digest
        keep one row. A row whose size or content digest differs from the
        record is replaced: the record's facts come from the bytes just
        verified, and the catalog is never trusted over the files (ADR 0037).
        The encoding is recorded for the blob. A revalidation row, when one
        is given, replaces any older row of its request key, and the
        partial's row, when its name is given, is deleted.

        Args:
            blob: The blob's record.
            encoding: The content encoding that the blob was served with.
            revalidation: The row that lets a later run revalidate the file,
                or `None`; it must name the same blob.
            partial: The name of the partial file that became the blob, or
                `None`.

        Raises:
            InternalError: If the revalidation row names another blob than
                the one added, which is misuse by the caller.
        """
        ...

    async def remove_blob(self, raw_sha256: str) -> None:
        """Delete a blob's row, its encodings, and its revalidation rows, at once.

        The three go in one transaction, before the blob's file is removed,
        so that no row outlives its file.

        Args:
            raw_sha256: The digest string of the blob's bytes as served.
        """
        ...

    async def partials(self, request_key: str) -> tuple[PartialRow, ...]:
        """Read the rows of every partial file of one request.

        Args:
            request_key: The digest string of the request URL's canonical text.

        Returns:
            The rows, sorted by name.
        """
        ...

    async def put_partial(self, row: PartialRow) -> None:
        """Write a partial's row, replacing any row of its name.

        Args:
            row: The row.
        """
        ...

    async def remove_partial(self, name: str) -> None:
        """Delete a partial's row, when it has one.

        Args:
            name: The partial file's name in `tmp/`.
        """
        ...

    async def revalidation(self, request_key: str) -> RevalidationRow | None:
        """Read the revalidation row of one request.

        Args:
            request_key: The digest string of the request URL's canonical text.

        Returns:
            The row, or `None` when there is none.
        """
        ...

    async def drop_revalidations(self, raw_sha256: str) -> None:
        """Delete every revalidation row of a blob, as when a read of it failed.

        Args:
            raw_sha256: The digest string of the blob's bytes as served.
        """
        ...

    async def add_rebuilt_blobs(self, blobs: Sequence[BlobRecord]) -> None:
        """Write the blob rows of a rebuild into a new, empty catalog.

        A rebuild restores the blob rows alone, and no encoding, revalidation,
        or partial row.

        Args:
            blobs: The record of each blob whose file passed its check.
        """
        ...


@dataclass(frozen=True, slots=True, kw_only=True)
class TableRecord:
    """One record set's table that the store holds, and the catalog's row of it.

    The record-set digest names the table ("The Record-Set Digest" in the
    lock specification), and it is computed from the three digests here.

    Attributes:
        digest: The record-set digest, a digest string.
        name: The record set's full name, which is informative: two record
            sets with one description and the same records share a digest.
        records: The number of records.
        schema_sha256: The digest of the record set's schema description.
        root_sha256: The data root.
        license_root_sha256: The license root.
    """

    digest: str
    name: str
    records: int
    schema_sha256: str
    root_sha256: str
    license_root_sha256: str

    def __post_init__(self) -> None:
        """Check the fields.

        Raises:
            InternalError: If a digest is not a digest string, the name is
                not a record-set name, or the count is not an integer from 0
                to 2**53 - 1.
        """
        _check_digest(self.digest, "a table's record-set digest")
        if type(self.name) is not str or _RECORD_SET_NAME.fullmatch(self.name) is None:
            msg = "a table's name is a record-set name"
            raise InternalError(msg)
        if type(self.records) is not int or not 0 <= self.records <= MAX_INTEGER:
            msg = f"a table's records are an integer from 0 to {MAX_INTEGER}"
            raise InternalError(msg)
        _check_digest(self.schema_sha256, "a table's schema_sha256")
        _check_digest(self.root_sha256, "a table's root_sha256")
        _check_digest(self.license_root_sha256, "a table's license_root_sha256")


@dataclass(frozen=True, slots=True, kw_only=True)
class SnapshotRow:
    """The catalog's row of one snapshot, with the record sets that it holds.

    Attributes:
        snapshot_id: The snapshot ID, a digest string.
        record_sets: The record-set digest of each of its record sets.
    """

    snapshot_id: str
    record_sets: frozenset[str]

    def __post_init__(self) -> None:
        """Check the fields.

        Raises:
            InternalError: If the snapshot ID is not a digest string, or the
                record sets are not a `frozenset` of digest strings.
        """
        _check_digest(self.snapshot_id, "a snapshot ID")
        if type(self.record_sets) is not frozenset or not all(
            is_digest_string(digest) for digest in self.record_sets
        ):
            msg = "a snapshot's record sets are a frozenset of digest strings"
            raise InternalError(msg)


class SnapshotCatalog(Protocol):
    """The catalog's rows of record sets and snapshots, which its version 2 adds.

    A record set's row is added after its table is durable, and a
    snapshot's rows after its `snapshot.lock` is, so that every row has its
    file; the rebuild restores both from the files that pass their checks.
    `gc` reads none of them: its referenced set comes from the retrieval
    manifests under `snapshots/` (ADR 0037, ADR 0080).

    `provsnap._store.catalog` implements it over SQLite, with the methods of
    `Catalog`.
    """

    async def record_set(self, digest: str) -> TableRecord | None:
        """Read a record set's row by its record-set digest.

        Args:
            digest: The record-set digest, a digest string.

        Returns:
            The row, or `None` when there is none, or when the row is damaged
            and so is not trusted.
        """
        ...

    async def add_record_set(self, table: TableRecord) -> None:
        """Record a record set whose table is in place.

        The row is added unless one has the digest. A row with the digest
        is replaced when it is damaged or its record count differs, and is
        otherwise kept. Two record sets with one description and the same
        records share a digest and a table, and the row keeps the name it
        was added with, as the table's file keeps the name it was written
        with.

        Args:
            table: The table's record, as the table store returned it.
        """
        ...

    async def snapshot(self, snapshot_id: str) -> SnapshotRow | None:
        """Read a snapshot's rows by its snapshot ID.

        Args:
            snapshot_id: The snapshot ID, a digest string.

        Returns:
            The snapshot's row with the digests of its record sets, or
            `None` when it has no row, or when its rows are damaged and so
            are not trusted.
        """
        ...

    async def add_snapshot(self, snapshot: SnapshotRow) -> None:
        """Record a snapshot whose `snapshot.lock` is in place, in one transaction.

        The snapshot's row and a row for each of its record sets are added.
        Rows that the snapshot has already are kept when they agree with
        these, and replaced when they do not. The snapshot ID covers
        `content` alone, while each record-set digest includes the license
        root from `licensing`, so one ID can carry other digests.

        Args:
            snapshot: The snapshot's row.
        """
        ...

    async def add_rebuilt_record_sets(self, tables: Sequence[TableRecord]) -> None:
        """Write the record-set rows of a rebuild into a new, empty catalog.

        Args:
            tables: The record of each table that verified against the
                digest it is stored under.
        """
        ...

    async def add_rebuilt_snapshots(self, snapshots: Sequence[SnapshotRow]) -> None:
        """Write the snapshot rows of a rebuild into a new, empty catalog.

        Args:
            snapshots: The row of each snapshot whose `snapshot.lock` the
                lock reader accepted.
        """
        ...


class TableWriter(Protocol):
    """The writing of one record set's table, while its context is open.

    `TableStore.open_table` yields it. Its caller adds the record set's rows
    in batches, then finishes the table once.
    """

    async def add(self, batch: pa.RecordBatch) -> None:
        """Add a batch of the record set's rows.

        Args:
            batch: Rows in any order, with the declared columns and every
                reserved column, `_record_sha256` and the license columns
                included.
        """
        ...

    async def finish(self) -> TableRecord:
        """Sort the rows by `_id`, compute the digests, and store the table.

        A table already stored under the digest is verified first, and kept
        when it passes; one that fails is replaced, as ADR 0072 heals a
        blob. The store adds no catalog row; its caller does.

        Returns:
            The stored table's record.

        Raises:
            DuplicateRecordIdError: If two rows share an `_id`.
        """
        ...


class TableStore(Protocol):
    """The port through which provsnap keeps record sets' tables (ADR 0081).

    Each table lies once under its record-set digest, and is read back in
    `_id` order. Each operation does its disk work in worker threads, so a
    caller on the event loop awaits it (ADR 0009), and every failure that it
    reports is one of the errors of `provsnap._store.errors` or a data error
    that carries its origin.

    `provsnap._store.tables` implements it over the store's files.
    """

    def open_table(
        self, name: str, description: Schema
    ) -> AbstractAsyncContextManager[TableWriter]:
        """Open the writing of one record set's table.

        The context removes what it wrote unless the table was finished.

        Args:
            name: The record set's full name, which the table keeps as an
                informative name.
            description: The record set's checked schema description, which
                the table keeps and its records are hashed by.

        Returns:
            A context that yields the writer.
        """
        ...

    async def has_table(self, digest: str) -> bool:
        """Say whether the store holds a table under a record-set digest.

        Args:
            digest: The record-set digest, a digest string.

        Returns:
            Whether a table's file lies under the digest.
        """
        ...

    def read_table(self, digest: str) -> AsyncGenerator[pa.RecordBatch]:
        """Read a table's rows back in `_id` order, in batches of bounded size.

        Args:
            digest: The record-set digest, a digest string.

        Returns:
            The batches, with every column that the table holds.

        Raises:
            TableUnreadableError: If the table's file cannot be decoded.
        """
        ...

    async def verify_table(
        self, digest: str, *, expected: TableRecord | None = None
    ) -> TableRecord | None:
        """Verify a table against the digest it is stored under.

        Every record's hash is computed again from the stored values and the
        stored description, then the count, both roots, and the record-set
        digest. The errors carry the stored origin, and name the record set
        by the name in `expected`, or the table by its digest.

        Args:
            digest: The record-set digest that the table is stored under.
            expected: The record that a lock gives the table, whose digest is
                `digest`, or `None` to check the table against its digest
                alone, as the rebuild does.

        Returns:
            The table's record, computed from its rows, or `None` when no
            table lies under the digest.

        Raises:
            TableUnreadableError: If the file cannot be decoded, or its stored
                description is not the one in `expected`.
            UnsortedIndexError: If the rows are not in `_id` order.
            DuplicateRecordIdError: If two rows share an `_id`.
            IndexLockMismatchError: If the count or a root is not the one
                in `expected`, or the computed record-set digest is not
                `digest`.
        """
        ...


@dataclass(frozen=True, slots=True, kw_only=True)
class Resolution:
    """What `resolve` returns: the releases upstream, and its state marker.

    Attributes:
        releases: The releases that upstream lists, from which the core
            resolves the pin, or `None` for a rolling source.
        upstream_state: The state marker that the adapter observed, such as
            an ETag or a release date ("`context`" in the lock
            specification), or `None`.
    """

    releases: tuple[Release, ...] | None
    upstream_state: str | None = None

    def __post_init__(self) -> None:
        """Check the fields.

        Raises:
            PluginInvalidError: If the releases are neither `None` nor a tuple
                of `Release`, or the marker is neither `None` nor 1 to 255
                printable ASCII characters, spaces included.
        """
        if self.releases is not None and (
            type(self.releases) is not tuple
            or not all(type(release) is Release for release in self.releases)
        ):
            msg = "a resolution's releases are None or a tuple of Release"
            raise PluginInvalidError(msg)
        if self.upstream_state is not None and (
            type(self.upstream_state) is not str
            or _UPSTREAM_STATE.fullmatch(self.upstream_state) is None
        ):
            msg = (
                "an upstream state marker is None or 1 to 255 printable ASCII"
                " characters, spaces included"
            )
            raise PluginInvalidError(msg)

    @override
    def __repr__(self) -> str:
        """Show the releases' count and whether a marker is present, not the marker.

        The marker may be an ETag, whose value no `repr` of the ports shows.

        Returns:
            The class name, the number of releases or `rolling`, and whether
            a state marker is present.
        """
        releases = (
            "rolling" if self.releases is None else f"releases {len(self.releases)}"
        )
        marker = "no state marker" if self.upstream_state is None else "a state marker"
        return f"Resolution({releases}, {marker})"


class AdapterContext(Protocol):
    """What an adapter works through: a bound transport, stored blobs, and the clock.

    Every read that goes through `read_api` or `download` stores the body as
    a blob and lists it in the run's retrieval manifest, so the default
    `fetch` and any adapter that uses them store each body that they read.
    A URL outside the adapter's hosts is refused with `UrlNotAllowedError`
    before it reaches the network (ADR 0031).
    """

    @property
    def transport(self) -> Transport:
        """The run's transport, bound to the adapter's hosts."""
        ...

    @property
    def clock(self) -> Clock:
        """The run's clock."""
        ...

    def read_blob(self, raw_sha256: str) -> AsyncGenerator[bytes]:
        """Read a stored blob's bytes in chunks, hashed on every read (ADR 0072).

        Args:
            raw_sha256: The digest string of the blob's bytes as served, as a
                `Retrieved` gives it.

        Returns:
            The chunks, which hold the blob's bytes in order; the caller
            trusts what it derived only once the generator has ended without
            an error, as `BlobStore.read_blob` says.
        """
        ...

    async def read_api(
        self,
        request: PlannedRequest | str,
        *,
        body: bytes | None = None,
        content_type: str | None = None,
    ) -> Retrieved:
        """Read one API response whole, store its body, and hand it back.

        When `request` carries a `body` (or `body` is passed with a URL), the
        request is sent as a read-only `POST` with `reads_only=True` and the
        optional `Content-Type` header (ADR 0093); otherwise it is sent as
        `GET`.

        Args:
            request: A planned request whose response class is `api`, or the
                URL of a read outside the plan, as `resolve` and `plan` make.
            body: The request body bytes for a read-only `POST` outside the
                plan; must be `None` when `request` is a `PlannedRequest`.
            content_type: The `Content-Type` header value sent with `body`;
                must be `None` when `body` is `None`.

        Returns:
            The retrieved response, with its decoded body, and the planned
            request when one was given.
        """
        ...

    async def download(self, request: PlannedRequest) -> Retrieved:
        """Download one file into the store, and hand back its blob.

        Args:
            request: A planned request whose response class is `file`; its
                declared size bounds the download, and its unpacked size the
                check of free space.

        Returns:
            The retrieved file, without a body: its bytes are read with
            `read_blob`.
        """
        ...


class SourceAdapter(Protocol):
    """The port of one upstream source, such as a provider of public data (ADR 0031).

    An adapter declares itself as class attributes, which
    `provsnap._core.adapters.check_declarations` checks, and works through
    four methods, each of which takes the context first. It never opens a
    file, a socket, or a process, and never hashes, assigns a license, or
    writes the lock: the engine does each. The protocol is provisional until
    provsnap 0.1.
    """

    @property
    def id(self) -> str:
        """The source ID."""
        ...

    @property
    def hosts(self) -> tuple[str, ...]:
        """The origins the adapter may reach, `https://<host>[:<port>]`."""
        ...

    @property
    def normalize_version(self) -> int:
        """The version of the adapter's transform, at least 1."""
        ...

    @property
    def record_sets(self) -> Mapping[str, RecordSetDeclaration]:
        """Each full record-set name, with its declaration."""
        ...

    @property
    def selection(self) -> SelectionRule | None:
        """The selection rule, or `None` where the lock specification fixes one."""
        ...

    @property
    def ceilings(self) -> Ceilings:
        """The request ceiling of each host, and the byte ceiling of a run."""
        ...

    async def resolve(
        self, context: AdapterContext, source: NormalizedSource
    ) -> Resolution:
        """Read the releases and state upstream, from which the core resolves the pin.

        Args:
            context: The adapter's context.
            source: The recipe's source, normalized.

        Returns:
            The releases, or `None` for a rolling source, and the upstream
            state marker, or `None`.
        """
        ...

    async def plan(
        self, context: AdapterContext, source: NormalizedSource, pin: Pin
    ) -> Plan:
        """Plan the requests that the selection needs at the pin.

        Args:
            context: The adapter's context, for the reads that planning needs.
            source: The recipe's source, normalized.
            pin: The resolved pin.

        Returns:
            The planned requests, and the requested IDs already known to be
            missing, with their reasons.
        """
        ...

    async def fetch(self, context: AdapterContext, plan: Plan) -> tuple[Retrieved, ...]:
        """Send the plan's requests through the context.

        The base class of `provsnap.sources` gives a default, which sends them
        one at a time in plan order and stops at the first failure.

        Args:
            context: The adapter's context.
            plan: The plan, as `plan` returned it and the core accepted it.

        Returns:
            One retrieved artifact for each planned request, in plan order,
            each as the context returned it.
        """
        ...

    def normalize(
        self, context: AdapterContext, source: NormalizedSource, retrieved: Retrieved
    ) -> AsyncIterator[tuple[str, pa.RecordBatch]]:
        """Turn one retrieved artifact into record batches.

        It is called once for each retrieved artifact whose request is marked
        for normalizing.

        Args:
            context: The adapter's context, whose `read_blob` reads a file.
            source: The recipe's source, normalized.
            retrieved: The retrieved artifact.

        Returns:
            Pairs of a declared full record-set name and a batch of its
            records, with the declared schema exactly.
        """
        ...
