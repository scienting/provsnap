# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Self-tests for the network guard in `tests/_guards/network.py`.

These tests run under the session's guard, which the `_guards.plugin`
plugin installs, so a refused call here shows that the guard is in force in
an ordinary test. If the guard were missing, the connection tests would time
out after a second against an unrouted address instead of raising the guard's
error. The child-process tests start real Python processes, and the doctest
test runs pytest itself on a module outside `tests/`.
"""

import contextlib
import http.server
import os
import re
import socket
import subprocess
import sys
import threading
import urllib.request
from collections.abc import Callable, Generator, Iterator
from pathlib import Path

import anyio
import httpx2
import pytest

from _guards import gate
from _guards.network import (
    DEAD_PROXY,
    NO_PROXY,
    PROXY_VARIABLES,
    NetworkAccessError,
    NetworkGuard,
    getaddrinfo_refusal,
    is_loopback_host,
)
from _guards.syntax import REPOSITORY
from _guards.synthetic import run_pytest, write_pytest_project, write_tree

# RFC 5737 reserves this block for documentation; it is never routed.
TEST_NET_1 = "192.0.2.1"
# RFC 3849 reserves this block for documentation.
DOCUMENTATION_V6 = "2001:db8::1"
# RFC 6761 guarantees that names under `.invalid` never resolve.
UNRESOLVABLE = "example.invalid"


def _connect(host: str) -> None:
    with socket.socket() as sock:
        sock.settimeout(1)
        sock.connect((host, 9))


def _connect_ex(host: str) -> None:
    with socket.socket() as sock:
        sock.settimeout(1)
        sock.connect_ex((host, 9))


def _connect_v6(host: str) -> None:
    with socket.socket(socket.AF_INET6) as sock:
        sock.settimeout(1)
        sock.connect((host, 9, 0, 0))


def _create_connection(host: str) -> None:
    socket.create_connection((host, 9), timeout=1).close()


def _getaddrinfo(host: str) -> None:
    socket.getaddrinfo(host, 80)


def _getaddrinfo_by_keyword(host: str) -> None:
    socket.getaddrinfo(host=host, port=80, type=socket.SOCK_STREAM)


def _gethostbyname(host: str) -> None:
    socket.gethostbyname(host)


def _gethostbyname_ex(host: str) -> None:
    socket.gethostbyname_ex(host)


def _gethostbyaddr(host: str) -> None:
    socket.gethostbyaddr(host)


def _getnameinfo(host: str) -> None:
    socket.getnameinfo((host, 80), 0)


def _sendto(host: str) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.sendto(b"x", (host, 9))


def _sendto_with_flags(host: str) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.sendto(b"x", 0, (host, 9))


def _sendmsg(host: str) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.sendmsg([b"x"], [], 0, (host, 9))


def _refused(target: str) -> str:
    return re.escape(repr(target))


@pytest.mark.parametrize(
    ("attempt", "host"),
    [
        (_connect, TEST_NET_1),
        (_connect_ex, TEST_NET_1),
        (_create_connection, TEST_NET_1),
        (_connect_v6, DOCUMENTATION_V6),
        (_connect, UNRESOLVABLE),
        (_create_connection, UNRESOLVABLE),
        (_sendto, TEST_NET_1),
        (_sendto_with_flags, TEST_NET_1),
        (_sendmsg, TEST_NET_1),
    ],
    ids=[
        "connect",
        "connect_ex",
        "create_connection",
        "connect-ipv6",
        "connect-by-name",
        "create_connection-by-name",
        "sendto",
        "sendto-with-flags",
        "sendmsg",
    ],
)
def test_a_connection_beyond_loopback_is_refused(
    attempt: Callable[[str], None], host: str
) -> None:
    """Connecting to a documentation address or a name raises the guard's error."""
    with pytest.raises(NetworkAccessError, match=_refused(host)):
        attempt(host)


@pytest.mark.parametrize(
    ("lookup", "host"),
    [
        (_getaddrinfo, UNRESOLVABLE),
        (_getaddrinfo_by_keyword, UNRESOLVABLE),
        (_gethostbyname, UNRESOLVABLE),
        (_gethostbyname_ex, UNRESOLVABLE),
        (_gethostbyaddr, TEST_NET_1),
        (_getnameinfo, TEST_NET_1),
    ],
    ids=[
        "getaddrinfo",
        "getaddrinfo-by-keyword",
        "gethostbyname",
        "gethostbyname_ex",
        "gethostbyaddr",
        "getnameinfo",
    ],
)
def test_a_lookup_beyond_loopback_is_refused(
    lookup: Callable[[str], None], host: str
) -> None:
    """A forward or reverse lookup raises the guard's error, not `gaierror`.

    A real lookup of a `.invalid` name fails with `socket.gaierror`, so
    the guard's error shows that the lookup never ran.
    """
    with pytest.raises(NetworkAccessError, match=_refused(host)):
        lookup(host)


def test_a_refused_lookup_never_reaches_the_resolver() -> None:
    """The guard judges the arguments before it calls the real function."""
    queried: list[object] = []

    def resolver(host: object, _port: object) -> list[object]:
        queried.append(host)
        return []

    guarded = NetworkGuard().wrap("resolver", resolver, getaddrinfo_refusal)
    with pytest.raises(NetworkAccessError):
        guarded(UNRESOLVABLE, 80)
    assert queried == []
    guarded("localhost", 80)
    assert queried == ["localhost"]


@pytest.fixture
def listener() -> Iterator[socket.socket]:
    """A TCP server socket listening on 127.0.0.1.

    Yields:
        The listening socket.
    """
    with socket.create_server(("127.0.0.1", 0)) as server:
        yield server


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_a_loopback_connection_is_allowed(listener: socket.socket, host: str) -> None:
    """A connection to a local server succeeds, by address and by name."""
    port = listener.getsockname()[1]
    with socket.create_connection((host, port), timeout=5):
        pass
    with socket.socket() as sock:
        sock.settimeout(5)
        assert sock.connect_ex(("127.0.0.1", port)) == 0


def _ipv6_listener() -> socket.socket:
    try:
        return socket.create_server(("::1", 0), family=socket.AF_INET6)
    except OSError:
        pytest.skip(gate.NO_IPV6_LOOPBACK)


def test_an_ipv6_loopback_connection_is_allowed() -> None:
    """A connection to a local server on `::1` succeeds."""
    with _ipv6_listener() as server:
        port = server.getsockname()[1]
        with socket.create_connection(("::1", port), timeout=5):
            pass


def test_resolving_localhost_is_allowed() -> None:
    """Looking up `localhost` returns only loopback addresses."""
    addresses = {info[4][0] for info in socket.getaddrinfo("localhost", 80)}
    assert addresses
    assert all(is_loopback_host(address) for address in addresses)


def test_anyio_reaches_loopback_but_not_beyond(listener: socket.socket) -> None:
    """`anyio`, which provsnap's network layer will use, meets the same guard.

    `anyio` resolves names in a worker thread and connects through asyncio's
    event loop, so this covers both paths.
    """
    port = listener.getsockname()[1]

    async def connect_locally() -> None:
        stream = await anyio.connect_tcp("127.0.0.1", port)
        await stream.aclose()

    async def resolve_remotely() -> None:
        await anyio.getaddrinfo(UNRESOLVABLE, 80)

    anyio.run(connect_locally)
    with pytest.raises(NetworkAccessError):
        anyio.run(resolve_remotely)


@pytest.mark.parametrize(
    "host",
    [
        "127.0.0.1",
        "127.255.255.254",
        "::1",
        "::1%lo",
        "0:0:0:0:0:0:0:1",
        "::ffff:127.0.0.1",
        "localhost",
        b"127.0.0.1",
    ],
)
def test_loopback_hosts(host: object) -> None:
    """Loopback addresses in every spelling, and `localhost`, are loopback."""
    assert is_loopback_host(host)


@pytest.mark.parametrize(
    "host",
    [
        TEST_NET_1,
        DOCUMENTATION_V6,
        UNRESOLVABLE,
        "0.0.0.0",  # noqa: S104 - a value under test, not a bind address
        "::",
        "::ffff:192.0.2.1",
        "127.1",
        "localhost.",
        "LOCALHOST",
        "",
        None,
        1,
        b"\xff",
    ],
)
def test_other_hosts_are_not_loopback(host: object) -> None:
    """Everything else, including names that might resolve to loopback, is not."""
    assert not is_loopback_host(host)


def test_a_suspended_guard_lets_calls_through() -> None:
    """While suspended, a guarded function calls the original for any host."""
    queried: list[object] = []

    def resolver(host: object, _port: object) -> list[object]:
        queried.append(host)
        return []

    guard = NetworkGuard()
    guarded = guard.wrap("resolver", resolver, getaddrinfo_refusal)
    with guard.suspended():
        guarded(UNRESOLVABLE, 80)
    assert queried == [UNRESOLVABLE]
    with pytest.raises(NetworkAccessError):
        guarded(UNRESOLVABLE, 80)


def test_install_and_uninstall_restore_the_socket_module() -> None:
    """A guard replaces every entry point, and uninstalling restores them."""
    before = (socket.socket.connect, socket.getaddrinfo, socket.create_connection)
    guard = NetworkGuard()
    guard.install()
    try:
        assert socket.getaddrinfo is not before[1]
        assert guard.displaced() == []
        with pytest.raises(RuntimeError, match="already installed"):
            guard.install()
    finally:
        guard.uninstall()
    assert (socket.socket.connect, socket.getaddrinfo, socket.create_connection) == (
        before
    )
    assert guard.displaced() == ["the network guard is not installed"]


def test_the_error_is_not_an_os_error() -> None:
    """Code that handles network failures cannot mistake a refusal for one."""
    assert not issubclass(NetworkAccessError, OSError)


def test_a_datagram_to_loopback_is_allowed() -> None:
    """`sendto` and `sendmsg` reach a local datagram socket."""
    with (
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as server,
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client,
    ):
        server.bind(("127.0.0.1", 0))
        server.settimeout(5)
        address = server.getsockname()
        client.sendto(b"one", address)
        client.sendmsg([b"two"], [], 0, address)
        assert {server.recv(16), server.recv(16)} == {b"one", b"two"}


def _child(*flags: str, code: str) -> subprocess.CompletedProcess[str]:
    # The command is this interpreter running a fixed snippet from this file.
    return subprocess.run(  # noqa: S603 - see the comment above
        [sys.executable, *flags, "-c", code],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def test_a_child_python_process_is_refused() -> None:
    """A child Python installs the guard from the session's `sitecustomize.py`."""
    code = f"import socket\nsocket.create_connection(({TEST_NET_1!r}, 9), timeout=1)"
    result = _child(code=code)
    assert result.returncode == 1
    assert "NetworkAccessError: the network guard refused" in result.stderr


def test_a_child_that_honors_proxies_reaches_only_the_dead_proxy() -> None:
    """A proxy-honoring client, such as urllib or curl, is sent to a dead proxy.

    The child runs with `-I`, which skips the `sitecustomize.py`, so only
    the proxy variables stand between it and the network. Like curl, urllib
    reads them from the environment.
    """
    code = (
        "import urllib.error, urllib.request\n"
        "print(urllib.request.getproxies()['http'])\n"
        "try:\n"
        f"    urllib.request.urlopen('http://{TEST_NET_1}/', timeout=5)\n"
        "except urllib.error.URLError as error:\n"
        "    print(type(error.reason).__name__)\n"
    )
    result = _child("-I", code=code)
    assert result.stdout.split() == [DEAD_PROXY, "ConnectionRefusedError"]


def test_the_session_environment_confines_child_processes() -> None:
    """The proxy variables and `PYTHONPATH` are set for every child."""
    for name in PROXY_VARIABLES:
        assert os.environ[name] == DEAD_PROXY
    assert os.environ["NO_PROXY"] == os.environ["no_proxy"] == NO_PROXY
    first = Path(os.environ["PYTHONPATH"].split(os.pathsep)[0])
    assert (first / "sitecustomize.py").is_file()


def test_doctests_outside_the_test_suite_are_guarded(tmp_path: Path) -> None:
    """The plugin, not `conftest.py`, guards doctests collected from any module.

    This test runs pytest with `-I`, so the session's `sitecustomize.py`
    cannot do the guarding, and on a module outside `tests/`, so
    `conftest.py` is never loaded. The doctest expects the guard's error;
    without the plugin, it would get a timeout instead and fail. An
    interpreter started with `-I` also ignores `PYTHONHASHSEED`, so the child
    runs outside the gate, which would refuse its unrecorded hash seed.
    """
    probe = '''\
        """Probe.

        >>> import socket
        >>> socket.create_connection(("192.0.2.1", 9), timeout=1)
        ... # doctest: +IGNORE_EXCEPTION_DETAIL
        Traceback (most recent call last):
        _guards.network.NetworkAccessError: refused
        """
        '''
    write_tree(tmp_path, {"probe.py": probe})
    result = run_pytest(
        REPOSITORY,
        "-c",
        str(REPOSITORY / "pytest.toml"),
        "--rootdir",
        str(REPOSITORY),
        "--doctest-modules",
        str(tmp_path / "probe.py"),
        environment={gate.CHECK_FLAG: None},
        isolated=True,
    )
    assert result.returncode == pytest.ExitCode.OK, result.stdout + result.stderr
    assert "1 passed" in result.stdout


def test_a_test_that_displaces_the_guard_fails(tmp_path: Path) -> None:
    """Replacing a guarded function without restoring it fails at teardown."""
    write_pytest_project(
        tmp_path,
        {
            "tests/test_leak.py": """\
                import socket


                def test_leaks() -> None:
                    socket.getaddrinfo = lambda *args, **kwargs: []
                """,
        },
        conftest=False,
    )
    result = run_pytest(tmp_path, "-q")
    assert result.returncode == pytest.ExitCode.TESTS_FAILED, result.stdout
    assert "1 passed, 1 error" in result.stdout
    assert "the network guard is not in place: getaddrinfo" in result.stdout


class _Hello(http.server.BaseHTTPRequestHandler):
    """Answers every GET with `ok`."""

    def do_GET(self) -> None:
        """Send `ok`."""
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")


class _HTTPServer6(http.server.HTTPServer):
    """An HTTP server on an IPv6 address."""

    address_family = socket.AF_INET6


@contextlib.contextmanager
def _http_server(host: str) -> Generator[str]:
    """Serve `_Hello` on a loopback address in a background thread.

    Args:
        host: The loopback address to listen on.

    Yields:
        The server's URL.
    """
    ipv6 = ":" in host
    try:
        server = (_HTTPServer6 if ipv6 else http.server.HTTPServer)((host, 0), _Hello)
    except OSError:
        if not ipv6:
            raise
        pytest.skip(gate.NO_IPV6_LOOPBACK)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        name = f"[{host}]" if ipv6 else host
        yield f"http://{name}:{server.server_address[1]}/"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_httpx2_reaches_every_loopback_address_directly() -> None:
    """`127.0.0.0/8` in `NO_PROXY` keeps 127.0.0.2 off the dead proxy."""
    with _http_server("127.0.0.2") as url, httpx2.Client(timeout=5) as client:
        assert client.get(url).text == "ok"


@pytest.mark.parametrize("client", ["httpx2", "urllib"])
def test_clients_reach_ipv6_loopback_directly(client: str) -> None:
    """`::1` and `[::1]` in `NO_PROXY` keep IPv6 loopback off the proxy."""
    with _http_server("::1") as url:
        if client == "httpx2":
            with httpx2.Client(timeout=5) as session:
                body = session.get(url).text
        else:
            with urllib.request.build_opener().open(url, timeout=5) as response:
                body = response.read().decode("ascii")
    assert body == "ok"
