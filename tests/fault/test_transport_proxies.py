# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests of how the real transport resolves and uses proxies, `provsnap._net.transport`.

`proxy_for` reads the proxy variables from the mapping that the transport is
given, and nothing else, so a table over mappings pins its rules. The fault
cases then run the transport against the fault server and its CONNECT
proxy. A request goes through a proxy that only a variable names, which
must see it arrive as a CONNECT. A `NO_PROXY` entry that names the host
sends the request direct, and an entry for another host changes nothing.
The proxy's credentials reach it apart from its URL, and no record of the
transport shows them.
"""

import base64
from collections.abc import Mapping

import anyio
import pytest
from exact_errors import raises_exactly

from fault.harness import HANG_GUARD, StartServer
from fault.scenarios import LOCALHOST, Origin, Proxy, Reply, Route, Scenario, Tls
from fault.server import Certificates, FaultServer
from provsnap._net.errors import (
    ConnectFailedError,
    NetworkError,
    SettingUnusableError,
    TlsFailedError,
)
from provsnap._net.events import ProxyInUse
from provsnap._net.transport import HttpTransport, proxy_for, proxy_url, user_agent
from provsnap._net.urls import (
    ProxyCredentials,
    ProxyScheme,
    ProxyUrl,
    UrlOrigin,
    parse_proxy,
)
from provsnap._ports import Method, Request, ResponseClass

CANARY = "canary-proxy-9d17"
RCSB = UrlOrigin("data.rcsb.org")
LOCAL = UrlOrigin("localhost", 8443)
PROXY = "http://proxy.example:3128"


def _proxy(host: str, port: int = 3128) -> ProxyUrl:
    return ProxyUrl(ProxyScheme.HTTP, host, port)


# The rules, over mappings


@pytest.mark.parametrize(
    ("environ", "expected"),
    [
        ({}, None),
        ({"HTTPS_PROXY": PROXY}, _proxy("proxy.example")),
        (
            {"https_proxy": "http://lower.example:1", "HTTPS_PROXY": PROXY},
            _proxy("lower.example", 1),
        ),
        ({"https_proxy": "", "HTTPS_PROXY": PROXY}, None),
        (
            {
                "https_proxy": "",
                "HTTPS_PROXY": PROXY,
                "all_proxy": "http://all.example:2",
            },
            _proxy("all.example", 2),
        ),
        (
            {"HTTPS_PROXY": "", "ALL_PROXY": "http://all.example:2"},
            _proxy("all.example", 2),
        ),
        (
            {"HTTPS_PROXY": PROXY, "ALL_PROXY": "http://all.example:2"},
            _proxy("proxy.example"),
        ),
        (
            {"all_proxy": "http://a.example:1", "ALL_PROXY": "http://b.example:2"},
            _proxy("a.example", 1),
        ),
        ({"all_proxy": "", "ALL_PROXY": "http://b.example:2"}, None),
        ({"http_proxy": PROXY, "HTTP_PROXY": PROXY}, None),
        ({"Https_Proxy": PROXY}, None),
        (
            {"HTTPS_PROXY": f"https://user:{CANARY}@proxy.example"},
            ProxyUrl(
                ProxyScheme.HTTPS,
                "proxy.example",
                443,
                ProxyCredentials("user", CANARY),
            ),
        ),
    ],
    ids=[
        "none",
        "upper",
        "lower-first",
        "empty-lower-hides-upper",
        "empty-lower-falls-to-all",
        "empty-upper-ignored",
        "https-before-all",
        "all-lower-first",
        "empty-all-lower-hides-upper",
        "http-not-read",
        "mixed-case-not-read",
        "credentials",
    ],
)
def test_the_proxy_variables_are_read_in_order(
    environ: dict[str, str], expected: ProxyUrl | None
) -> None:
    """Lowercase first, `https` before `all`, and an empty value as stdlib reads it."""
    assert proxy_for(RCSB, environ) == expected


@pytest.mark.parametrize(
    ("no_proxy", "origin", "applies"),
    [
        ("*", RCSB, True),
        ("data.rcsb.org", RCSB, True),
        (".rcsb.org", RCSB, True),
        ("rcsb.org", RCSB, True),
        ("csb.org", RCSB, False),
        ("DATA.RCSB.ORG", RCSB, True),
        ("  data.rcsb.org  ", RCSB, True),
        ("data.rcsb.org:443", RCSB, True),
        ("data.rcsb.org:8443", RCSB, False),
        ("localhost:8443", LOCAL, True),
        ("localhost:443", LOCAL, False),
        ("localhost", LOCAL, True),
        ("example.org,data.rcsb.org", RCSB, True),
        ("other.example", RCSB, False),
        (",,", RCSB, False),
        (".", RCSB, False),
        ("*.rcsb.org", RCSB, False),
        ("data.rcsb.org.", RCSB, False),
        ("127.0.0.1,::1,[::1],[::1]:8443,10.0.0.0/8,::/0", LOCAL, False),
    ],
)
def test_a_no_proxy_entry_applies_by_its_rules(
    no_proxy: str, origin: UrlOrigin, *, applies: bool
) -> None:
    """`*`, the host, a suffix at a dot, a port alone; never an address."""
    expected = None if applies else _proxy("proxy.example")
    assert proxy_for(origin, {"HTTPS_PROXY": PROXY, "NO_PROXY": no_proxy}) == expected


@pytest.mark.parametrize(
    ("environ", "applies"),
    [
        ({"no_proxy": "other.example", "NO_PROXY": "data.rcsb.org"}, False),
        ({"no_proxy": "data.rcsb.org", "NO_PROXY": "other.example"}, True),
        ({"no_proxy": "", "NO_PROXY": "data.rcsb.org"}, False),
        ({"NO_PROXY": ""}, False),
    ],
    ids=["lower-first", "lower-applies", "empty-lower-hides-upper", "empty-upper"],
)
def test_the_no_proxy_variables_are_read_lowercase_first(
    environ: dict[str, str], *, applies: bool
) -> None:
    """The same rule for an empty value as the proxy variables."""
    expected = None if applies else _proxy("proxy.example")
    assert proxy_for(RCSB, {"HTTPS_PROXY": PROXY, **environ}) == expected


@pytest.mark.parametrize(
    ("environ", "source"),
    [
        ({"HTTPS_PROXY": "socks5://proxy.example:1080"}, "HTTPS_PROXY"),
        ({"https_proxy": "proxy.example:3128"}, "https_proxy"),
        ({"ALL_PROXY": "ftp://proxy.example"}, "ALL_PROXY"),
        (
            {"HTTPS_PROXY": "socks5://proxy.example:1080", "NO_PROXY": "*"},
            "HTTPS_PROXY",
        ),
    ],
    ids=["socks", "no-scheme", "ftp", "even-when-excluded"],
)
def test_a_proxy_value_that_cannot_be_used_fails_when_the_transport_is_built(
    environ: dict[str, str], source: str
) -> None:
    """The error names the variable, and no exclusion hides a bad value."""
    message = (
        f"the proxy URL in {source} cannot be used: it does not start with http://"
        " or https://"
    )
    with raises_exactly(SettingUnusableError, message):
        proxy_for(RCSB, environ)
    with raises_exactly(SettingUnusableError, message):
        HttpTransport([RCSB], environ=environ)


@pytest.mark.parametrize(
    ("value", "netloc"),
    [
        ("http://[::1]:3128", b"[::1]:3128"),
        ("https://[2001:DB8::1]", b"[2001:db8::1]"),
        (f"http://user:{CANARY}@127.0.0.1:8080/", b"127.0.0.1:8080"),
        ("http://Proxy.Example.:80", b"proxy.example"),
    ],
)
def test_a_proxy_s_url_is_built_from_its_parts(value: str, netloc: bytes) -> None:
    """An IPv6 host goes in brackets, and no user-info goes into the URL."""
    proxy = parse_proxy(value, source="HTTPS_PROXY")
    built = proxy_url(proxy)
    assert built.netloc == netloc
    assert (built.scheme, built.userinfo) == (proxy.scheme.value, b"")
    assert CANARY not in str(built)


# Through the fault server's proxy


def _scenario(*proxies: Proxy) -> Scenario:
    return Scenario(
        origins=(Origin("main"),),
        routes=(Route("main", "GET", "/x", (Reply(200, body=b"tunneled"),)),),
        proxies=proxies or (Proxy("proxy"),),
    )


def _main(server: FaultServer) -> UrlOrigin:
    return UrlOrigin(LOCALHOST, server.port("main"))


async def _fetch(
    server: FaultServer, certificates: Certificates, environ: Mapping[str, str]
) -> tuple[HttpTransport, bytes]:
    transport = HttpTransport(
        [_main(server)], environ=environ, ca_bundle=certificates.authority
    )
    request = Request(
        method=Method.GET,
        url=server.url("main", "/x"),
        response_class=ResponseClass.FILE,
    )
    with anyio.fail_after(HANG_GUARD):
        async with transport, transport.send(request) as response:
            body = b"".join([piece async for piece in response.body])
    return transport, body


@pytest.mark.anyio
async def test_a_proxy_that_only_a_variable_names_receives_the_connect(
    fault_server: StartServer, fault_certificates: Certificates
) -> None:
    """The tunnel's request names the origin, and the proxy's host is recorded."""
    server = fault_server(_scenario())
    environ = {"HTTPS_PROXY": server.proxy_url("proxy")}
    transport, body = await _fetch(server, fault_certificates, environ)
    assert body == b"tunneled"
    (connect,) = server.at("proxy")
    main = _main(server)
    assert (connect.method, connect.target) == ("CONNECT", main.authority)
    assert connect.header("User-Agent") == user_agent("hello@scient.ing")
    assert connect.header("Proxy-Authorization") is None
    (request,) = server.at("main")
    assert (request.method, request.target) == ("GET", "/x")
    assert transport.info.proxies == (
        ProxyInUse(origin=str(main), proxy_host=LOCALHOST),
    )


@pytest.mark.anyio
@pytest.mark.parametrize("no_proxy", ["localhost", "other.example"])
async def test_a_no_proxy_entry_sends_only_its_own_host_direct(
    fault_server: StartServer, fault_certificates: Certificates, no_proxy: str
) -> None:
    """An entry for the host goes direct, through its mount; another changes nothing."""
    server = fault_server(_scenario())
    environ = {"HTTPS_PROXY": server.proxy_url("proxy"), "NO_PROXY": no_proxy}
    transport, body = await _fetch(server, fault_certificates, environ)
    assert body == b"tunneled"
    direct = no_proxy == "localhost"
    assert [arrival.method for arrival in server.at("proxy")] == (
        [] if direct else ["CONNECT"]
    )
    assert [arrival.target for arrival in server.at("main")] == ["/x"]
    assert len(transport.info.proxies) == (0 if direct else 1)


@pytest.mark.anyio
async def test_a_proxy_s_credentials_reach_it_apart_and_appear_nowhere(
    fault_server: StartServer, fault_certificates: Certificates
) -> None:
    """The proxy checks them, and no record of the transport shows them."""
    password = f"pa:ss/{CANARY}"
    server = fault_server(_scenario(Proxy("proxy", credentials=("user", password))))
    environ = {"HTTPS_PROXY": server.proxy_url("proxy", ("user", password))}
    transport, body = await _fetch(server, fault_certificates, environ)
    assert body == b"tunneled"
    (connect,) = server.at("proxy")
    token = base64.b64encode(f"user:{password}".encode()).decode("ascii")
    assert connect.header("Proxy-Authorization") == f"Basic {token}"
    for shown in (repr(transport.info), transport.info.model_dump_json()):
        assert CANARY not in shown
        assert token not in shown


@pytest.mark.anyio
async def test_a_tls_proxy_s_certificate_is_verified_and_named_with_the_origin(
    fault_server: StartServer, fault_certificates: Certificates
) -> None:
    """A proxy reached over TLS whose certificate fails is not passed as the origin.

    The proxy here is a listener whose certificate comes from an authority
    that nothing trusts; the request fails at once, before any tunnel.
    """
    scenario = Scenario(
        origins=(Origin("main"), Origin("proxy", tls=Tls.UNTRUSTED)),
        routes=(Route("main", "GET", "/x", (Reply(200),)),),
    )
    server = fault_server(scenario)
    environ = {"HTTPS_PROXY": f"https://{LOCALHOST}:{server.port('proxy')}"}
    main = _main(server)
    with raises_exactly(
        TlsFailedError,
        f"the certificate of {main}, or of its proxy, did not verify for"
        f' "{server.url("main", "/x")}"',
    ):
        await _fetch(server, fault_certificates, environ)
    assert {record.origin for record in server.connections} == {"proxy"}
    assert server.arrivals == ()


@pytest.mark.anyio
async def test_a_proxy_that_refuses_the_tunnel_leaves_no_connection(
    fault_server: StartServer, fault_certificates: Certificates
) -> None:
    """A proxy that answers the CONNECT with a 407 is a connection that failed."""
    server = fault_server(_scenario(Proxy("proxy", credentials=("user", "right"))))
    environ = {"HTTPS_PROXY": server.proxy_url("proxy", ("user", f"wrong-{CANARY}"))}
    seen: list[NetworkError] = []
    with raises_exactly(
        ConnectFailedError,
        f'could not connect to {_main(server)} for "{server.url("main", "/x")}"',
    ):
        try:
            await _fetch(server, fault_certificates, environ)
        except NetworkError as error:
            seen.append(error)
            raise
    (error,) = seen
    assert error.library_error == "ProxyError"
    assert CANARY not in str(error)
    assert server.at("main") == ()


@pytest.mark.anyio
async def test_a_proxy_variable_of_the_process_alone_is_not_read(
    fault_server: StartServer,
    fault_certificates: Certificates,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The process names a proxy that the mapping does not, so none is used."""
    server = fault_server(_scenario())
    for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, server.proxy_url("proxy"))
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    transport, body = await _fetch(server, fault_certificates, {})
    assert body == b"tunneled"
    assert server.at("proxy") == ()
    assert transport.info.proxies == ()
