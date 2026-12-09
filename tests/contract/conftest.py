# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The implementations of the `Transport` port that the contract suite runs.

`TRANSPORTS` lists each implementation once, by name, and the `transport`
fixture runs every test of `test_transport.py` against each, on asyncio and
on trio. An implementation is a function of the session's certificates that
returns a `fault.harness.OpenTransport`. Given a scenario, that opens a
transport for the scenario's origins and yields a `fault.harness.Exchange`.
The exchange holds the transport, the origins by name, and the peer whose
log the test reads: the fault server's, or the fake's own.

Both are listed here: the in-memory fake, and the real transport on the
fault server.
"""

from collections.abc import AsyncGenerator, Callable, Collection
from contextlib import asynccontextmanager

import pytest

from fakes.transport import FakeTransport, fake_ports
from fault.harness import Exchange, OpenTransport, origins_of, policy_table
from fault.scenarios import Scenario
from fault.server import Certificates, FaultServer
from provsnap._net.policy import Numbers
from provsnap._net.transport import HttpTransport


def open_fake(certificates: Certificates) -> OpenTransport:
    """Open the in-memory fake, which needs no certificate.

    Args:
        certificates: The session's certificates, which the fake ignores.

    Returns:
        The opener.
    """
    del certificates

    @asynccontextmanager
    async def open_transport(
        scenario: Scenario,
        *,
        api: Collection[str] = (),
        allowed: Collection[str] | None = None,
        contact: str | None = None,
        numbers: Numbers | None = None,
    ) -> AsyncGenerator[Exchange]:
        ports = fake_ports(scenario)
        origins = origins_of(
            {origin.name: ports[origin.name] for origin in scenario.origins}
        )
        fake = FakeTransport(
            scenario,
            ports=ports,
            policies=policy_table(origins, api=api, numbers=numbers),
            allowed=None if allowed is None else [origins[name] for name in allowed],
            contact=contact,
        )
        yield Exchange(transport=fake, peer=fake, origins=origins)
        fake.check()

    return open_transport


def open_real(certificates: Certificates) -> OpenTransport:
    """Open the real transport on a fault server that runs the scenario.

    The transport trusts the session's test authority through the added CA
    bundle, and it is given an empty environment, so nothing of the
    process's own reaches it.

    Args:
        certificates: The session's certificates.

    Returns:
        The opener.
    """

    @asynccontextmanager
    async def open_transport(
        scenario: Scenario,
        *,
        api: Collection[str] = (),
        allowed: Collection[str] | None = None,
        contact: str | None = None,
        numbers: Numbers | None = None,
    ) -> AsyncGenerator[Exchange]:
        with FaultServer(scenario, certificates) as server:
            origins = origins_of(
                {origin.name: server.port(origin.name) for origin in scenario.origins}
            )
            reachable = (
                origins.values() if allowed is None else [origins[n] for n in allowed]
            )
            async with HttpTransport(
                reachable,
                environ={},
                policies=policy_table(origins, api=api, numbers=numbers),
                contact=contact,
                ca_bundle=certificates.authority,
            ) as real:
                yield Exchange(transport=real, peer=server, origins=origins)

    return open_transport


TRANSPORTS: dict[str, Callable[[Certificates], OpenTransport]] = {
    "fake": open_fake,
    "real": open_real,
}
"""Every implementation of the port that the contract suite runs, by name."""


@pytest.fixture(params=sorted(TRANSPORTS))
def transport(
    request: pytest.FixtureRequest, fault_certificates: Certificates
) -> OpenTransport:
    """Give each contract test one implementation of the port in turn.

    Args:
        request: The requesting test's context, which names the
            implementation.
        fault_certificates: The session's certificates.

    Returns:
        The implementation's opener.
    """
    return TRANSPORTS[str(request.param)](fault_certificates)
