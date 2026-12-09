# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The network guard: the test suite reaches nothing beyond loopback.

The guard replaces the socket module's connection, sending, and
name-resolution entry points with versions that check the address or host
name first. A refused call raises `NetworkAccessError` before the real
function runs, so it never opens a connection, never sends a datagram, and
never sends a DNS query. Loopback stays open, so a test can run a local
server, such as a fault-injection server.

Patching the standard library here is not a mock of a dependency. The guard
does not stand in for anything provsnap calls, and it never simulates a
result: an allowed call runs the real function unchanged, and a refused call
fails loudly. It is a fence around the test process, like a firewall rule,
and the code under test still meets real sockets and real fakes.

Guarded entry points: `socket.socket.connect`, `socket.socket.connect_ex`,
`socket.socket.sendto`, `socket.socket.sendmsg`,
`socket.create_connection`, `socket.getaddrinfo`,
`socket.gethostbyname`, `socket.gethostbyname_ex`,
`socket.gethostbyaddr`, and `socket.getnameinfo`. Every Python socket is a
`socket.socket`, so the methods also cover `ssl.SSLSocket` and the
asyncio event loop that anyio runs on, and asyncio resolves names through
`socket.getaddrinfo`.

Allowed: addresses in 127.0.0.0/8, `::1`, either one written as an
IPv4-mapped IPv6 address, and the name `localhost`. Also allowed: any socket
that is not an internet socket (such as an `AF_UNIX` socket), `getaddrinfo`
with no host, which looks nothing up, and `sendmsg` without an address, on a
socket that `connect` already checked.

Child processes: this module imports only the standard library, so that a
`sitecustomize.py` from `write_sitecustomize` can install the same guard in
any child Python process. `child_environment` also points the proxy variables
at a dead proxy on loopback, which routes any client that honors them, such
as `curl` or `urllib`, to a refused connection.

Limits: code that bypasses the socket module is not seen. That covers native
extensions that open their own sockets (such as pyarrow's S3 and HTTP
filesystems) and the private `_socket` module. A module that bound a
resolver function to its own name, as in `from socket import getaddrinfo`,
before the guard was installed keeps the unguarded function, but the
connection that follows is still refused. A child Python started with `-I`,
`-E`, or `-S` skips the `sitecustomize.py`, and a child program that
ignores the proxy variables, such as a raw socket tool, is not confined.
"""

import contextlib
import functools
import ipaddress
import socket
from collections.abc import Callable, Generator
from pathlib import Path
from typing import Protocol

_INTERNET_FAMILIES = frozenset({socket.AF_INET, socket.AF_INET6})

DEAD_PROXY = "http://127.0.0.1:9"
"""A proxy URL on loopback where nothing listens, so every connection fails."""

PROXY_VARIABLES = (
    "ALL_PROXY",
    "HTTPS_PROXY",
    "HTTP_PROXY",
    "all_proxy",
    "http_proxy",
    "https_proxy",
)
"""The proxy variables, in both cases, because clients disagree on the case."""

NO_PROXY_VARIABLES = ("NO_PROXY", "no_proxy")
# Clients read this list differently: httpx2 and curl match `127.0.0.0/8` as a
# network; urllib ignores CIDR entries, so it reaches only 127.0.0.1 directly and
# sends 127.0.0.2 to the dead proxy. For an IPv6 host, urllib matches only the
# bracketed form, `[::1]`, and httpx2 only the bare form, `::1`.
NO_PROXY = "localhost,127.0.0.0/8,::1,[::1]"
"""The hosts reached directly, so local servers stay reachable."""


class _Socket(Protocol):
    """Anything with an address family, such as a socket.

    The socket methods are defined on the private base class of
    `socket.socket`, so a judge of their calls accepts this protocol.
    """

    @property
    def family(self) -> int:
        """The socket's address family."""
        ...


class NetworkAccessError(RuntimeError):
    """Raised when a test reaches for a network address beyond loopback.

    It is deliberately not an `OSError`, so code that retries or handles
    network failures does not swallow it.

    Attributes:
        api: The guarded entry point that refused the call.
        target: The refused host or address, as `repr` shows it.
    """

    def __init__(self, api: str, target: str) -> None:
        """Build the error.

        Args:
            api: The guarded entry point that refused the call.
            target: The refused host or address, as `repr` shows it.
        """
        super().__init__(
            f"the network guard refused {api}({target}): tests outside tests/live/"
            " may reach only loopback (127.0.0.0/8, ::1, or localhost)"
        )
        self.api = api
        self.target = target


def is_loopback_host(host: object) -> bool:
    """Whether a host is the name `localhost` or a loopback address.

    Args:
        host: A host as the socket module accepts one: a `str`, ASCII bytes, or
            anything else, which is never loopback.

    Returns:
        `True` for `localhost`, addresses in 127.0.0.0/8, `::1`, and
        either one written as an IPv4-mapped IPv6 address. `False` for every
        other name, including names that might resolve to loopback, because
        resolving them is what the guard prevents.
    """
    if isinstance(host, bytes):
        try:
            host = host.decode("ascii")
        except UnicodeDecodeError:
            return False
    if not isinstance(host, str):
        return False
    if host == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped.is_loopback
    return address.is_loopback


def _host_of(address: object) -> object:
    if isinstance(address, tuple) and address:
        return address[0]
    return address


def _refusal(host: object) -> str | None:
    return None if is_loopback_host(host) else repr(host)


def _socket_refusal(sock: _Socket, address: object) -> str | None:
    if sock.family not in _INTERNET_FAMILIES:
        return None
    return _refusal(_host_of(address))


def connect_refusal(sock: _Socket, address: object, /) -> str | None:
    """Judge a `connect` or `connect_ex` call.

    Args:
        sock: The connecting socket.
        address: The address to connect to.

    Returns:
        `None` if the call is allowed; otherwise the refused host.
    """
    return _socket_refusal(sock, address)


def sendto_refusal(sock: _Socket, _data: object, /, *rest: object) -> str | None:
    """Judge a `sendto` call, whose address is always its last argument.

    Args:
        sock: The sending socket.
        _data: The data to send, which does not matter.
        *rest: The optional flags, then the address.

    Returns:
        `None` if the call is allowed; otherwise the refused host.
    """
    return _socket_refusal(sock, rest[-1] if rest else None)


def sendmsg_refusal(sock: _Socket, /, *args: object) -> str | None:
    """Judge a `sendmsg` call, whose fourth argument is the address.

    Args:
        sock: The sending socket.
        *args: The buffers, the ancillary data, the flags, and the address.
            Without an address, the socket is connected, and `connect`
            already judged its peer.

    Returns:
        `None` if the call is allowed; otherwise the refused host.
    """
    address = args[3] if len(args) > 3 else None
    return None if address is None else _socket_refusal(sock, address)


def create_connection_refusal(
    address: object, *_args: object, **_kwargs: object
) -> str | None:
    """Judge a `create_connection` call.

    Args:
        address: The `(host, port)` pair to connect to.
        *_args: The remaining positional arguments, which do not matter.
        **_kwargs: The remaining keyword arguments, which do not matter.

    Returns:
        `None` if the call is allowed; otherwise the refused host.
    """
    return _refusal(_host_of(address))


def getaddrinfo_refusal(host: object, *_args: object, **_kwargs: object) -> str | None:
    """Judge a `getaddrinfo` call.

    Args:
        host: The host to resolve. `None` looks nothing up and is allowed.
        *_args: The remaining positional arguments, which do not matter.
        **_kwargs: The remaining keyword arguments, which do not matter.

    Returns:
        `None` if the call is allowed; otherwise the refused host.
    """
    return None if host is None else _refusal(host)


def name_refusal(name: object, /) -> str | None:
    """Judge a `gethostbyname`, `gethostbyname_ex`, or `gethostbyaddr` call.

    Args:
        name: The hostname or address to look up.

    Returns:
        `None` if the call is allowed; otherwise the refused name.
    """
    return _refusal(name)


def getnameinfo_refusal(sockaddr: object, _flags: object, /) -> str | None:
    """Judge a `getnameinfo` call.

    Args:
        sockaddr: The socket address to look up.
        _flags: The lookup flags, which do not matter.

    Returns:
        `None` if the call is allowed; otherwise the refused host.
    """
    return _refusal(_host_of(sockaddr))


_MISSING = object()


class NetworkGuard:
    """Installs and removes the guarded socket entry points.

    A process needs one installed guard, which `process_guard` provides.
    While `suspended`, the guarded functions let every call through, which is
    how `tests/live/` reaches the internet.
    """

    def __init__(self) -> None:
        """Create a guard that is not yet installed."""
        self._installed: dict[tuple[object, str], object] = {}
        self._replaced: dict[tuple[object, str], object] = {}
        self._suspended = False

    @property
    def installed(self) -> bool:
        """Whether this guard's functions have been put in place."""
        return bool(self._installed)

    def wrap[**P, R](
        self,
        api: str,
        original: Callable[P, R],
        refusal: Callable[P, str | None],
    ) -> Callable[P, R]:
        """Guard one function.

        Args:
            api: The name that error messages give the function.
            original: The function to guard.
            refusal: Judges each call's arguments: `None` lets the call
                through, and any string is the refused target.

        Returns:
            A function with the original's signature, which raises
            `NetworkAccessError` before calling the original if the call is
            refused.
        """

        @functools.wraps(original)
        def guarded(*args: P.args, **kwargs: P.kwargs) -> R:
            if not self._suspended:
                refused = refusal(*args, **kwargs)
                if refused is not None:
                    raise NetworkAccessError(api, refused)
            return original(*args, **kwargs)

        return guarded

    def _guarded_functions(self) -> dict[tuple[object, str], object]:
        sock = socket.socket
        return {
            (sock, "connect"): self.wrap(
                "socket.socket.connect", sock.connect, connect_refusal
            ),
            (sock, "connect_ex"): self.wrap(
                "socket.socket.connect_ex", sock.connect_ex, connect_refusal
            ),
            (sock, "sendto"): self.wrap(
                "socket.socket.sendto", _loose(sock.sendto), sendto_refusal
            ),
            (sock, "sendmsg"): self.wrap(
                "socket.socket.sendmsg", _loose(sock.sendmsg), sendmsg_refusal
            ),
            (socket, "create_connection"): self.wrap(
                "socket.create_connection",
                socket.create_connection,
                create_connection_refusal,
            ),
            (socket, "getaddrinfo"): self.wrap(
                "socket.getaddrinfo", socket.getaddrinfo, getaddrinfo_refusal
            ),
            (socket, "gethostbyname"): self.wrap(
                "socket.gethostbyname", socket.gethostbyname, name_refusal
            ),
            (socket, "gethostbyname_ex"): self.wrap(
                "socket.gethostbyname_ex", socket.gethostbyname_ex, name_refusal
            ),
            (socket, "gethostbyaddr"): self.wrap(
                "socket.gethostbyaddr", socket.gethostbyaddr, name_refusal
            ),
            (socket, "getnameinfo"): self.wrap(
                "socket.getnameinfo", socket.getnameinfo, getnameinfo_refusal
            ),
        }

    def install(self) -> None:
        """Replace the socket entry points with guarded versions.

        Raises:
            RuntimeError: If the guard is already installed.
        """
        if self._installed:
            msg = "the network guard is already installed"
            raise RuntimeError(msg)
        guarded = self._guarded_functions()
        for (owner, name), function in guarded.items():
            # A method inherited from the private base class is not in the
            # class's own namespace; uninstalling then deletes the override.
            self._replaced[owner, name] = vars(owner).get(name, _MISSING)
            setattr(owner, name, function)
        self._installed = guarded

    def uninstall(self) -> None:
        """Restore the original socket entry points; a no-op if not installed."""
        for (owner, name), previous in self._replaced.items():
            if previous is _MISSING:
                delattr(owner, name)
            else:
                setattr(owner, name, previous)
        self._replaced = {}
        self._installed = {}

    def displaced(self) -> list[str]:
        """List the guarded entry points that something else has replaced.

        Returns:
            The names of the entry points that no longer hold the guarded
            function, or a single explanation if the guard is not installed.
        """
        if not self._installed:
            return ["the network guard is not installed"]
        return [
            name
            for (owner, name), function in self._installed.items()
            if getattr(owner, name) is not function
        ]

    @contextlib.contextmanager
    def suspended(self) -> Generator[None]:
        """Let every call through for the duration of a `with` block.

        Yields:
            Nothing; the guard is suspended until the block exits.
        """
        previous = self._suspended
        self._suspended = True
        try:
            yield
        finally:
            self._suspended = previous


def _loose(method: Callable[..., int]) -> Callable[..., int]:
    # `sendto` and `sendmsg` are overloaded in the type stubs, and a `ParamSpec`
    # cannot capture an overload, so the guard sees them as variadic. Their
    # judges read the arguments by position, as the methods do.
    return method


_PROCESS_GUARD = NetworkGuard()


def process_guard() -> NetworkGuard:
    """Return this process's one network guard, installed or not.

    The pytest plugin and a child's `sitecustomize.py` both use it, so a
    child pytest session suspends the same guard that its startup installed.

    Returns:
        The process's guard.
    """
    return _PROCESS_GUARD


def child_environment() -> dict[str, str]:
    """The environment variables that confine a child process's HTTP clients.

    Returns:
        Every proxy variable set to `DEAD_PROXY`, and the no-proxy variables
        set to `NO_PROXY`.
    """
    environment = dict.fromkeys(PROXY_VARIABLES, DEAD_PROXY)
    environment.update(dict.fromkeys(NO_PROXY_VARIABLES, NO_PROXY))
    return environment


def write_sitecustomize(directory: Path, guards_parent: Path) -> Path:
    """Write a `sitecustomize.py` that installs the guard in a child process.

    Python imports `sitecustomize` at startup from the first directory on
    its path that has one, so prepending `directory` to `PYTHONPATH`
    guards every child Python process that the environment reaches.

    Args:
        directory: Where to write the file.
        guards_parent: The directory that holds the `_guards` package, which
            the file appends to `sys.path`.

    Returns:
        The written file.
    """
    path = directory / "sitecustomize.py"
    path.write_text(
        _SITECUSTOMIZE.format(guards_parent=str(guards_parent)), encoding="utf-8"
    )
    return path


_SITECUSTOMIZE = '''\
"""Install provsnap's network guard in this child of a test session."""

import sys

sys.path.append({guards_parent!r})

from _guards.network import process_guard

process_guard().install()
'''
