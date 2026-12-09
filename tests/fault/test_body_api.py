# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The API reader over the polite client and a transport, at the fault server.

`provsnap._net.body.read_api` reads an API response whole under its limit
group's two caps, on the bytes as served and on the decoded bytes, and
decodes gzip only with the pure core's decoder. These tests send through the
whole stack that an adapter uses: the reader, over the client, over each
implementation of the `Transport` port that `fault.harness.TRANSPORTS`
lists. So a hostile body meets every layer. The bodies are a length above
the cap, a body longer than it declares, and one with no length. They are
also a bomb, gzip that is truncated or trailed by other bytes, and an empty
body served as gzip. Each ends in a typed error, or, for the body longer
than it declares, in exactly the bytes declared. A gzip body arrives as
served, byte for byte, so no decoder of the HTTP library touched it.
"""

import gzip

import pytest

from fault.harness import (
    OpenWire,
    Rig,
    Spec,
    expect,
    get,
    run_scenario,
    table,
    wire_fixture,
)
from fault.scenarios import (
    End,
    Framing,
    Origin,
    Reply,
    Route,
    Scenario,
    gzip_bomb,
    gzip_members,
    gzip_trailed,
    gzip_truncated,
    seeded_bytes,
)
from provsnap._core.errors import InvalidGzipError
from provsnap._core.errors import Origin as DataOrigin
from provsnap._net.body import ApiBody, read_api
from provsnap._net.errors import DeadlineExceededError, ResponseTooLargeError
from provsnap._net.policy import Numbers
from provsnap._ports import ContentEncoding

pytestmark = pytest.mark.anyio

open_wire = wire_fixture()

NUMBERS = Numbers(api_max_served=4096, api_max_decoded=16384)
"""Caps of a few KiB, so that each case is small."""

SPEC = Spec(("main",), numbers=NUMBERS)

GZIP = (("Content-Encoding", "gzip"),)

HELD_DEADLINE = 2.0
"""A deadline that a held body meets, which the reader's caller chooses.

It runs on the event loop's real time. The body cut short before the held
one must come within it too, so it is long enough that a loaded machine
cannot miss that. Only a held body waits it out."""


def _scenario(reply: Reply) -> Scenario:
    return Scenario(
        origins=(Origin("main"),), routes=(Route("main", "GET", "/x", (reply,)),)
    )


async def _read(open_wire: OpenWire, reply: Reply) -> ApiBody:
    rig = Rig()
    read: list[ApiBody] = []
    async with (
        open_wire(_scenario(reply), policies=table(SPEC), clock=rig.clock) as wire,
        rig.client(wire) as client,
    ):
        policy = wire.policies.group_for(wire.origins["main"])

        async def work() -> None:
            read.append(
                await read_api(client, get(wire.url("main", "/x")), policy=policy)
            )

        await run_scenario(rig.clock, work)
    (body,) = read
    return body


async def _refused(
    open_wire: OpenWire,
    reply: Reply,
    error: type[ResponseTooLargeError | InvalidGzipError],
    message: str,
) -> tuple[ResponseTooLargeError | InvalidGzipError, int]:
    # Reads the reply and returns the error it must end in, and the count of
    # requests that arrived.
    rig = Rig()
    raised: list[ResponseTooLargeError | InvalidGzipError] = []
    async with (
        open_wire(_scenario(reply), policies=table(SPEC), clock=rig.clock) as wire,
        rig.client(wire) as client,
    ):
        policy = wire.policies.group_for(wire.origins["main"])
        url = wire.url("main", "/x")

        async def work() -> None:
            raised.append(
                await expect(
                    error,
                    message.format(url=url),
                    lambda: read_api(client, get(url), policy=policy),
                )
            )

        await run_scenario(rig.clock, work)
    (caught,) = raised
    return caught, len(wire.peer.arrivals)


async def test_a_declared_length_above_the_cap_is_refused(open_wire: OpenWire) -> None:
    """Before a byte of the body is read, after one request."""
    size = NUMBERS.api_max_served + 1
    error, arrivals = await _refused(
        open_wire,
        Reply(200, body=bytes(size)),
        ResponseTooLargeError,
        'the response from "{url}" declares a length above its cap of'
        f" {NUMBERS.api_max_served} bytes",
    )
    assert isinstance(error, ResponseTooLargeError)
    assert error.attempts_used == 1
    assert arrivals == 1


@pytest.mark.parametrize("framing", [Framing.CLOSE, Framing.CHUNKED])
async def test_a_body_with_no_length_is_cut_off_at_the_cap(
    open_wire: OpenWire, framing: Framing
) -> None:
    """It is read under the same cap, and stops as soon as it passes it."""
    body = seeded_bytes("no length", 4 * NUMBERS.api_max_served)
    error, arrivals = await _refused(
        open_wire,
        Reply(200, body=body, framing=framing, chunk=1024),
        ResponseTooLargeError,
        f'the response from "{{url}}" passed its cap of {NUMBERS.api_max_served} bytes',
    )
    assert isinstance(error, ResponseTooLargeError)
    assert arrivals == 1


async def test_a_body_longer_than_it_declares_is_read_only_as_far_as_declared(
    open_wire: OpenWire,
) -> None:
    """The bytes past the declared length are never part of the response."""
    body = seeded_bytes("longer", 2048)
    reply = Reply(200, body=body, declared_length=512, end=End.CLOSE)
    read = await _read(open_wire, reply)
    assert (read.served, read.decoded) == (body[:512], body[:512])


async def test_a_bomb_stops_at_the_decoded_cap(open_wire: OpenWire) -> None:
    """A member far under the served cap that decodes past the decoded one."""
    bomb = gzip_bomb(64 * NUMBERS.api_max_decoded)
    assert len(bomb) <= NUMBERS.api_max_served
    error, _ = await _refused(
        open_wire,
        Reply(200, headers=GZIP, body=bomb),
        ResponseTooLargeError,
        'the response from "{url}" decodes to more than its cap of'
        f" {NUMBERS.api_max_decoded} bytes",
    )
    assert isinstance(error, ResponseTooLargeError)
    assert error.attempts_used == 1


async def test_a_gzip_body_arrives_as_served_and_is_decoded_by_the_core(
    open_wire: OpenWire,
) -> None:
    """Several members decode to the parts joined; the served bytes are unchanged."""
    members = gzip_members(b"first member\n", b"second member\n")
    read = await _read(open_wire, Reply(200, headers=GZIP, body=members))
    assert read.content_encoding is ContentEncoding.GZIP
    assert read.served == members
    assert read.decoded == b"first member\nsecond member\n"
    assert gzip.decompress(read.served) == read.decoded


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (
            gzip_truncated(b"cut short\n"),
            "the file ends inside a gzip member's trailer",
        ),
        (
            gzip_trailed(b"trailed\n"),
            "data that is not a gzip member follows the last member",
        ),
        (b"", "the file ends inside a gzip member's header"),
    ],
    ids=["truncated", "trailed", "empty"],
)
async def test_gzip_that_does_not_decode_is_upstream_data(
    open_wire: OpenWire, body: bytes, message: str
) -> None:
    """The core's decoder refuses it, and the error carries the upstream origin."""
    error, arrivals = await _refused(
        open_wire, Reply(200, headers=GZIP, body=body), InvalidGzipError, message
    )
    assert isinstance(error, InvalidGzipError)
    assert error.origin is DataOrigin.UPSTREAM
    assert arrivals == 1


async def test_a_body_that_breaks_off_is_read_again_through_the_client(
    open_wire: OpenWire,
) -> None:
    """The repeat first waits out a backoff, and the call states both attempts."""
    body = seeded_bytes("whole", 1000)
    cut = Reply(200, body=body, send=400, end=End.CLOSE)
    rig = Rig()
    scenario = Scenario(
        origins=(Origin("main"),),
        routes=(Route("main", "GET", "/x", (cut, Reply(200, body=body))),),
    )
    read: list[ApiBody] = []
    async with (
        open_wire(scenario, policies=table(SPEC), clock=rig.clock) as wire,
        rig.client(wire) as client,
    ):
        policy = wire.policies.group_for(wire.origins["main"])

        async def work() -> None:
            read.append(
                await read_api(client, get(wire.url("main", "/x")), policy=policy)
            )

        await run_scenario(rig.clock, work)
    (result,) = read
    assert (result.served, result.attempts_used) == (body, 2)
    repeat = 0.5 * NUMBERS.backoff_base
    assert [arrival.time for arrival in wire.peer.arrivals] == [0.0, repeat]


@pytest.mark.parametrize(
    ("broken", "attempts"), [(0, 1), (1, 2)], ids=["held-alone", "after-a-break"]
)
async def test_a_deadline_that_passes_mid_body_states_every_attempt_of_the_call(
    open_wire: OpenWire, broken: int, attempts: int
) -> None:
    """The client's deadline error gains the attempts of the reads that broke off.

    The client cancels the read when the deadline passes and raises its error
    as the response's context exits, so the reader never reads the error from
    the body. A body that broke off before the held one cost an attempt of
    the call, so the error then states two, as a copy caused by the client's
    own error, which states one. The held body alone states one, and its
    error is the client's own.

    The deadline runs on the event loop's real time. The held body never
    ends, so it waits the deadline out whatever the machine's speed; the body
    cut short must come within the same deadline, which is long enough for it
    on a loaded machine.
    """
    body = seeded_bytes("held", 1000)
    cut = Reply(200, body=body, send=400, end=End.CLOSE)
    held = Reply(200, body=body, send=0, end=End.HOLD)
    rig = Rig()
    scenario = Scenario(
        origins=(Origin("main"),),
        routes=(Route("main", "GET", "/x", (*[cut] * broken, held)),),
    )
    raised: list[DeadlineExceededError] = []
    async with (
        open_wire(scenario, policies=table(SPEC), clock=rig.clock) as wire,
        rig.client(wire) as client,
    ):
        policy = wire.policies.group_for(wire.origins["main"])
        url = wire.url("main", "/x")
        message = (
            f'the request to "{url}" did not end within its deadline of'
            f" {HELD_DEADLINE:g} s from its admission"
        )

        async def work() -> None:
            raised.append(
                await expect(
                    DeadlineExceededError,
                    message,
                    lambda: read_api(
                        client, get(url, deadline=HELD_DEADLINE), policy=policy
                    ),
                )
            )

        await run_scenario(rig.clock, work)
    (error,) = raised
    assert error.attempts_used == attempts
    assert len(wire.peer.arrivals) == broken + 1
    cause = error.__cause__
    if broken:
        assert isinstance(cause, DeadlineExceededError)
        assert cause.attempts_used == 1
    else:
        assert cause is None
