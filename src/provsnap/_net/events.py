# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The events that the network edge records, and the sink they are handed to.

ADR 0033 gives the run journal one line for each attempt, redirect hop, and
wait, with monotonic and wall-clock times, the host, the method, the path
with its secrets redacted, the status, the bytes, and the attempt number.
The network edge records those as `AttemptEvent`, `HopEvent`, and
`WaitEvent`, and three more kinds besides:

- `OpenedEvent`, once, when a client opens. It holds the contact string
  sent and whether it is the default (ADR 0034), and the trust source of TLS
  and whether a CA bundle was added. It also holds each proxy in use by its
  host only, the HTTP library's name and version (ADR 0032), and the rates
  in force.
- `ThrottleEvent`, for each change of a group's throttling status or rate,
  and for each pause with its length (ADR 0060, ADR 0064).
- `ClosedEvent`, when a client closes, on every path out.

Every event is a strict, frozen model with a sequence number that counts
with no gap for each client, and holds a URL only in redacted form
(ADR 0065). The code that builds a client hands each event to a sink: a
plain callable, not a port, that the network code calls on the event loop
and that must not block (ADR 0066). The run journal's file is the store's
sink, and the tests' sink keeps a list.
"""

from collections.abc import Callable
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import AfterValidator, ConfigDict, Field, TypeAdapter

from provsnap._core.model import Model, rule_error
from provsnap._net.errors import RedactedUrl
from provsnap._net.policy import GROUP_NAME_PATTERN
from provsnap._net.urls import is_proxy_host, origin_from_text
from provsnap._ports import Method


def _utc(value: datetime) -> datetime:
    if value.utcoffset() != timedelta(0):
        message = "the time is not in UTC"
        raise rule_error(message)
    return value


UtcTime = Annotated[datetime, AfterValidator(_utc)]
"""An aware time in UTC."""

FiniteFloat = Annotated[float, Field(allow_inf_nan=False)]
"""A finite number."""

SequenceNumber = Annotated[int, Field(ge=0)]
"""An event's sequence number, which counts from zero for each client."""


def _origin_text(value: str) -> str:
    if origin_from_text(value) is None:
        message = "the text is not an origin's, such as https://data.rcsb.org"
        raise rule_error(message)
    return value


def _proxy_host(value: str) -> str:
    if not is_proxy_host(value):
        message = "the text is not a host alone: a hostname or an IP address"
        raise rule_error(message)
    return value


OriginText = Annotated[str, AfterValidator(_origin_text)]
"""The text of an origin, as `str` writes a `provsnap._net.urls.UrlOrigin`:
`https://`, a hostname, and a port unless it is 443, and nothing else."""

ProxyHost = Annotated[str, AfterValidator(_proxy_host)]
"""A proxy's host alone, as `provsnap._net.urls.ProxyUrl.host` holds one."""

GroupName = Annotated[str, Field(pattern=GROUP_NAME_PATTERN)]
"""The name of a limit group."""

ErrorCode = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$")]
"""The string code of an error, such as `net.connect_failed`."""

ByteRange = Annotated[str, Field(pattern=r"^bytes=[0-9]+-[0-9]*$")]
"""The value of a `Range` header that asks for one range, as a resume does."""

Contact = Annotated[
    str, Field(pattern=r"^[\x20-\x27\x2a-\x3a\x3c-\x5b\x5d-\x7e]{1,128}$")
]
"""A contact string: printable ASCII with no parenthesis, semicolon,
backslash, or line break, from 1 to 128 characters. So it is always a valid
header comment, which RFC 9110 section 5.6.5 lets a backslash only start a
quoted pair in."""

DEFAULT_CONTACT = "hello@scient.ing"
"""The contact that the identifying header carries unless another is given
(ADR 0034)."""

LibraryName = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")]
"""A distribution's name, such as `httpx2`."""

LibraryVersion = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9.+!_-]{0,63}$")]
"""A distribution's version, such as `2.17.0`."""


class _EventModel(Model):
    """The base of the event models, which no error message shows the input of.

    A defect that builds an event from the wrong text could otherwise put a
    secret into the text of the validation error.
    """

    model_config = ConfigDict(hide_input_in_errors=True)


class ThrottleStatus(StrEnum):
    """A throttling status that a provider reports, from best to worst."""

    GREEN = "green"
    YELLOW = "yellow"
    RED = "red"
    BLACK = "black"


class HeaderState(StrEnum):
    """Why a response of a group with a throttling header reports no status.

    Neither is ever read as Green, and neither changes the rate (ADR 0060).
    """

    MISSING = "missing"
    """The response has no throttling header."""

    INVALID = "invalid"
    """The response's throttling header does not parse."""


class WaitReason(StrEnum):
    """Why a request waited on the clock."""

    RATE = "rate"
    """For the group's next rate slot."""

    RETRY = "retry"
    """For the backoff before a retry."""

    PAUSE = "pause"
    """For the end of the group's pause."""

    HOST_LOCK = "host_lock"
    """For the group's host lock, which another process held."""


class TrustSource(StrEnum):
    """Where the certificates that a transport trusts come from (ADR 0032)."""

    OPENSSL_DEFAULT = "openssl_default"
    """The file and directory compiled into OpenSSL, on Linux."""

    TRUSTSTORE = "truststore"
    """The platform's own store, through `truststore`, on macOS."""

    SSL_CERT_FILE = "ssl_cert_file"
    """The file that `SSL_CERT_FILE` names."""

    SSL_CERT_DIR = "ssl_cert_dir"
    """The directory that `SSL_CERT_DIR` names."""

    SSL_CERT_FILE_AND_DIR = "ssl_cert_file_and_dir"
    """Both the file and the directory that the two variables name."""


class _Event(_EventModel):
    """What every event holds.

    Attributes:
        seq: The event's number among the events of its client, counting
            from zero with no gap.
        monotonic: The `Clock` port's monotonic time, in seconds.
        wall: The `Clock` port's wall-clock time, in UTC.
    """

    seq: SequenceNumber
    monotonic: FiniteFloat
    wall: UtcTime


class ProxyInUse(_EventModel):
    """A proxy that a client sends an origin's requests through.

    Attributes:
        origin: The origin, such as `https://data.rcsb.org`.
        proxy_host: The proxy's host alone, with no user-info and no port.
    """

    origin: OriginText
    proxy_host: ProxyHost


class TransportInfo(_EventModel):
    """What a transport reports about itself when it opens.

    Attributes:
        contact: The contact string that the identifying header of
            ADR 0034 carries.
        default_contact: Whether that is the default contact of ADR 0034.
        trust_source: Where the trusted certificates come from.
        ca_bundle_added: Whether an added CA bundle is trusted as well.
        proxies: Each proxy in use, by origin.
        library: The HTTP library's name.
        library_version: The HTTP library's version.
    """

    contact: Contact
    default_contact: bool
    trust_source: TrustSource
    ca_bundle_added: bool
    proxies: tuple[ProxyInUse, ...] = ()
    library: LibraryName
    library_version: LibraryVersion


class GroupRate(_EventModel):
    """The rate in force for one limit group.

    Attributes:
        group: The group's name.
        rate: Its rate, in requests a second.
    """

    group: GroupName
    rate: Annotated[float, Field(gt=0, allow_inf_nan=False)]


class OpenedEvent(_Event):
    """The client opened.

    Attributes:
        kind: `opened`.
        transport: What the transport reports about itself.
        rates: The rate in force for each group that the client is bound to.
    """

    kind: Literal["opened"] = "opened"
    transport: TransportInfo
    rates: tuple[GroupRate, ...]


class _RequestEvent(_Event):
    """What every event about one request holds.

    Attributes:
        origin: The request's origin, such as `https://data.rcsb.org`.
        method: The request's method.
        target: The path and the query, redacted by
            `provsnap._net.urls.redact_target`.
        attempt: The number of the call's attempt, from 1.
    """

    origin: OriginText
    method: Method
    target: RedactedUrl
    attempt: Annotated[int, Field(ge=1)]


class _SentEvent(_RequestEvent):
    """What every event about a request that was sent holds.

    Its times are those of the request's admission.

    Attributes:
        status: The response's status, or `None` if no response head came.
        body_bytes: The bytes of the response body received, as served.
        byte_range: The `Range` header that the request sent, or `None`.
        error: The string code of the error that ended the exchange, or
            `None`.
        throttling: For a group with a throttling header, the worst status
            that the response reports, or why it reports none; `None` for
            any other group, or when no response head came.
    """

    status: Annotated[int, Field(ge=100, le=599)] | None
    body_bytes: Annotated[int, Field(ge=0)]
    byte_range: ByteRange | None = None
    error: ErrorCode | None = None
    throttling: ThrottleStatus | HeaderState | None = None


class AttemptEvent(_SentEvent):
    """One attempt of a call was sent.

    Attributes:
        kind: `attempt`.
    """

    kind: Literal["attempt"] = "attempt"


class HopEvent(_SentEvent):
    """One redirect hop of a call was sent.

    Attributes:
        kind: `hop`.
        hop: The number of the hop within its attempt, from 1.
    """

    kind: Literal["hop"] = "hop"
    hop: Annotated[int, Field(ge=1)]


class WaitEvent(_RequestEvent):
    """A request waited on the clock.

    Its times are those at which the wait began.

    Attributes:
        kind: `wait`.
        group: The limit group whose rate, pause, or host lock the request
            waited for.
        reason: Why it waited.
        seconds: How long it waited.
    """

    kind: Literal["wait"] = "wait"
    group: GroupName
    reason: WaitReason
    seconds: Annotated[float, Field(ge=0, allow_inf_nan=False)]


class ThrottleEvent(_Event):
    """A limit group's throttling status or rate changed, or it paused.

    Attributes:
        kind: `throttle`.
        group: The group's name.
        status: The worst throttling status among its recent responses, or
            `None` if none is recent.
        rate: The rate now in force, in requests a second.
        pause: The length of the pause that began, in seconds, or `None` if
            none began.
    """

    kind: Literal["throttle"] = "throttle"
    group: GroupName
    status: ThrottleStatus | None
    rate: Annotated[float, Field(gt=0, allow_inf_nan=False)]
    pause: Annotated[float, Field(gt=0, allow_inf_nan=False)] | None = None


class ClosedEvent(_Event):
    """The client closed.

    Attributes:
        kind: `closed`.
    """

    kind: Literal["closed"] = "closed"


type NetEvent = (
    OpenedEvent | AttemptEvent | HopEvent | WaitEvent | ThrottleEvent | ClosedEvent
)
"""Any event of the network edge."""

type EventSink = Callable[[NetEvent], None]
"""What the network edge hands its events to (ADR 0066).

It is called on the event loop, once for each event and in sequence order,
and it must not block: a sink that writes a file hands each event to a
writer of its own, in a worker thread (ADR 0009).
"""

EVENTS: TypeAdapter[NetEvent] = TypeAdapter(
    Annotated[
        OpenedEvent | AttemptEvent | HopEvent | WaitEvent | ThrottleEvent | ClosedEvent,
        Field(discriminator="kind"),
    ]
)
"""Validates any event, as an object or as JSON, by its `kind`."""
