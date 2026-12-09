# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests of the filter on the HTTP library's loggers, in `provsnap._net.transport`.

`httpx2` logs every request's whole URL at INFO, and at DEBUG `httpcore2`
prints every response header as received, the `Location` of a redirect and
a `Set-Cookie` value among them (ADR 0065). While a transport is open, one
filter rewrites the URL in an `httpx2` record about one of provsnap's
origins to its redacted form, and drops the `httpcore2` debug records of
provsnap's own exchanges. A record that other code logs outside such an
exchange passes unchanged. The filter is attached when the first transport
opens and removed when the last one closes, and it never raises.

Every test here runs with every logger at DEBUG, the libraries' own
included.
"""

import logging
from collections.abc import Iterator
from typing import override

import anyio
import httpx2
import pytest
from exact_errors import raises_exactly

from fault.harness import HANG_GUARD, StartServer
from fault.scenarios import (
    LOCALHOST,
    Origin,
    OriginUrl,
    Route,
    Scenario,
    redirect,
)
from fault.server import Certificates, FaultServer
from provsnap._core.errors import InternalError
from provsnap._net.transport import HttpTransport
from provsnap._net.urls import UrlOrigin
from provsnap._ports import Method, Request, ResponseClass

CANARY = "canary-logs-6b28"
TARGET = f"/x?api_key={CANARY}"
LIBRARY_LOGGERS = (
    "httpx2",
    "httpcore2.connection",
    "httpcore2.http11",
    "httpcore2.proxy",
)


@pytest.fixture
def every_record(
    caplog: pytest.LogCaptureFixture,
) -> Iterator[pytest.LogCaptureFixture]:
    """Capture every record of every logger, at DEBUG.

    Args:
        caplog: Pytest's capture of log records.

    Yields:
        The capture.
    """
    with caplog.at_level(logging.DEBUG):
        yield caplog


def _scenario() -> Scenario:
    return Scenario(
        origins=(Origin("main"), Origin("other")),
        routes=(
            Route(
                "main",
                "GET",
                TARGET,
                (
                    redirect(
                        302,
                        OriginUrl("other", f"/next?token={CANARY}"),
                        headers=(("Set-Cookie", f"session={CANARY}"),),
                    ),
                ),
            ),
        ),
    )


def _main(server: FaultServer) -> UrlOrigin:
    return UrlOrigin(LOCALHOST, server.port("main"))


def _transport(server: FaultServer, certificates: Certificates) -> HttpTransport:
    return HttpTransport([_main(server)], environ={}, ca_bundle=certificates.authority)


async def _fetch(transport: HttpTransport, url: str) -> int:
    request = Request(method=Method.GET, url=url, response_class=ResponseClass.FILE)
    with anyio.fail_after(HANG_GUARD):
        async with transport.send(request) as response:
            async for _ in response.body:
                pass
    return response.status


def _library_messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    # The event loop's own debug records are left out.
    return [
        record.getMessage()
        for record in caplog.records
        if record.name.partition(".")[0] in {"httpx2", "httpcore2"}
    ]


def _filters() -> dict[str, int]:
    return {name: len(logging.getLogger(name).filters) for name in LIBRARY_LOGGERS}


@pytest.mark.anyio
async def test_the_library_s_records_of_an_exchange_hold_no_secret(
    fault_server: StartServer,
    fault_certificates: Certificates,
    every_record: pytest.LogCaptureFixture,
) -> None:
    """The request line is redacted, and no header trace of the exchange is kept."""
    server = fault_server(_scenario())
    async with _transport(server, fault_certificates) as transport:
        assert await _fetch(transport, server.url("main", TARGET)) == 302
    messages = [record.getMessage() for record in every_record.records]
    assert not [message for message in messages if CANARY in message]
    requests = [
        record.getMessage()
        for record in every_record.records
        if record.name == "httpx2"
    ]
    assert requests == [
        f'HTTP Request: GET {_main(server)}/x?api_key=REDACTED "HTTP/1.1 302 Found"'
    ]
    assert not [
        record for record in every_record.records if record.name.startswith("httpcore2")
    ]


@pytest.mark.anyio
async def test_a_record_logged_outside_an_exchange_arrives_unchanged(
    fault_server: StartServer,
    fault_certificates: Certificates,
    every_record: pytest.LogCaptureFixture,
) -> None:
    """Other code's trace, and its request lines for other origins, pass as written.

    A record on the `httpx2` logger about one of provsnap's origins is
    redacted whoever logs it, in a mapping of arguments as in a tuple.
    """
    server = fault_server(_scenario())
    port = server.port("main")
    elsewhere = httpx2.URL(
        scheme="https", host="other.example", port=443, raw_path=TARGET.encode()
    )
    plain = httpx2.URL(scheme="http", host=LOCALHOST, port=port, raw_path=b"/x")
    ours = httpx2.URL(
        scheme="https", host=LOCALHOST, port=port, raw_path=TARGET.encode()
    )
    async with _transport(server, fault_certificates):
        logging.getLogger("httpcore2.http11").debug("trace %s", CANARY)
        logging.getLogger("httpx2").info("HTTP Request: GET %s", elsewhere)
        logging.getLogger("httpx2").info("HTTP Request: GET %s", plain)
        logging.getLogger("httpx2").info("HTTP Request: GET %s", ours)
        logging.getLogger("httpx2").info("%(url)s", {"url": ours})
    assert _library_messages(every_record) == [
        f"trace {CANARY}",
        f"HTTP Request: GET https://other.example{TARGET}",
        f"HTTP Request: GET http://localhost:{port}/x",
        f"HTTP Request: GET {_main(server)}/x?api_key=REDACTED",
        f"{_main(server)}/x?api_key=REDACTED",
    ]


@pytest.mark.anyio
async def test_the_filter_is_attached_while_any_transport_is_open(
    fault_server: StartServer, fault_certificates: Certificates
) -> None:
    """Once to each logger at the first opening, and gone at the last closing."""
    server = fault_server(_scenario())
    before = _filters()
    later = logging.getLogger("httpcore2.later")
    async with _transport(server, fault_certificates):
        attached = {name: count + 1 for name, count in before.items()}
        assert _filters() == attached
        assert len(later.filters) == 1
        async with _transport(server, fault_certificates):
            assert _filters() == attached
        assert _filters() == attached
    assert _filters() == before
    assert later.filters == []


@pytest.mark.anyio
async def test_closing_a_transport_that_is_not_open_leaves_the_filter_as_it_was() -> (
    None
):
    """A misused close is refused, so the count of open transports stays right."""
    before = _filters()
    origin = UrlOrigin("data.rcsb.org")
    with raises_exactly(
        InternalError, "a transport is closed once, and only after it opens"
    ):
        await HttpTransport([origin], environ={}).__aexit__(None, None, None)
    assert _filters() == before
    async with HttpTransport([origin], environ={}):
        assert _filters() == {name: count + 1 for name, count in before.items()}
    assert _filters() == before


@pytest.mark.anyio
async def test_a_host_with_an_xn_label_is_redacted_as_it_is_sent(
    every_record: pytest.LogCaptureFixture,
) -> None:
    """The library decodes such a host, so the filter reads the form it sends."""
    url = httpx2.URL(
        scheme="https",
        host="xn--bcher-kva.example",
        port=443,
        raw_path=TARGET.encode(),
    )
    async with HttpTransport([UrlOrigin("xn--bcher-kva.example")], environ={}):
        logging.getLogger("httpx2").info("HTTP Request: GET %s", url)
    assert _library_messages(every_record) == [
        "HTTP Request: GET https://xn--bcher-kva.example/x?api_key=REDACTED"
    ]


class _UnreadableUrl(httpx2.URL):
    """A URL whose scheme cannot be read, as a defect elsewhere might make one."""

    @property
    @override
    def scheme(self) -> str:
        msg = "unreadable"
        raise RuntimeError(msg)


@pytest.mark.anyio
async def test_the_filter_drops_a_record_it_cannot_read_and_never_raises(
    fault_server: StartServer,
    fault_certificates: Certificates,
    every_record: pytest.LogCaptureFixture,
) -> None:
    """A record whose URL raises when read is dropped, and logging goes on."""
    server = fault_server(_scenario())
    unreadable = _UnreadableUrl(
        scheme="https", host=LOCALHOST, port=server.port("main"), raw_path=b"/"
    )
    async with _transport(server, fault_certificates):
        logging.getLogger("httpx2").info("HTTP Request: GET %s", unreadable)
        logging.getLogger("httpx2").info("after")
    assert _library_messages(every_record) == ["after"]
