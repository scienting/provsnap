# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests of how the real transport maps the HTTP library's exceptions.

`provsnap._net.transport.LIBRARY_ERRORS` names what each exception class of
`httpx2` and `httpcore2` means. A test walks every module of the installed
library and fails on a class that the table lacks, so a release that adds
one cannot pass with no mapping. Each class then maps to the one typed error that
its meaning gives, with the URL redacted, the class's name kept as data, and
nothing of the library's text. The fault cases show the same for errors
raised in an exchange, each its one typed error with its whole message. None
carries the library's exception as its cause or context, so a formatted
traceback holds neither the library's names nor the canary in the URL.
"""

import importlib
import inspect
import pkgutil
import ssl
import traceback
from types import ModuleType

import anyio
import httpcore2
import httpx2
import pytest
from exact_errors import raises_exactly

from fault.harness import HANG_GUARD, StartServer, expect
from fault.scenarios import LOCALHOST, Drop, Origin, Reply, Route, Scenario
from fault.server import Certificates
from provsnap._core.errors import InternalError, ProvsnapError
from provsnap._net.errors import (
    ConnectFailedError,
    NetworkError,
    PhaseTimeoutError,
    ProtocolError,
    RedactedUrl,
    TlsFailedError,
    UrlNotAllowedError,
)
from provsnap._net.transport import (
    LIBRARY_ERRORS,
    HttpTransport,
    LibraryFailure,
    typed_error,
)
from provsnap._net.urls import UrlOrigin
from provsnap._ports import Method, Request, ResponseClass

CANARY = "canary-errors-3a70"
ORIGIN = UrlOrigin("data.rcsb.org")
SHOWN = RedactedUrl("https://data.rcsb.org/x?api_key=REDACTED")

OPTIONAL = frozenset({"click", "h2", "socksio", "wsproto"})
"""The optional dependencies of the library that provsnap does not install
(no `http2` extra in 0.1), whose modules therefore cannot be imported, and so
cannot raise anything."""


def _modules(package: ModuleType) -> list[ModuleType]:
    found = [package]
    for info in pkgutil.walk_packages(package.__path__, f"{package.__name__}."):
        try:
            found.append(importlib.import_module(info.name))
        except ModuleNotFoundError as error:
            if (error.name or "").partition(".")[0] not in OPTIONAL:
                raise
    return found


def _library_classes() -> set[type[BaseException]]:
    # Every exception class that the library defines, wherever it is
    # reachable. A warning is the library's advice to a developer, never a
    # failure of an exchange, so it is no error to map.
    classes: set[type[BaseException]] = set()
    for package in (httpx2, httpcore2):
        for module in _modules(package):
            for _, value in inspect.getmembers(module, inspect.isclass):
                if (
                    issubclass(value, BaseException)
                    and not issubclass(value, Warning)
                    and value.__module__.partition(".")[0] in {"httpx2", "httpcore2"}
                ):
                    classes.add(value)
    return classes


def test_every_exception_class_of_the_installed_library_is_mapped() -> None:
    """A class that a release adds fails here, rather than pass with no mapping."""
    classes = _library_classes()
    assert classes - set(LIBRARY_ERRORS) == set()
    assert set(LIBRARY_ERRORS) - classes == set()


_EXPECTED: dict[LibraryFailure, tuple[type[ProvsnapError], str]] = {
    LibraryFailure.CONNECT: (
        ConnectFailedError,
        f'could not connect to https://data.rcsb.org for "{SHOWN}"',
    ),
    LibraryFailure.CONNECT_TIMEOUT: (
        PhaseTimeoutError,
        f'the connect timeout passed for "{SHOWN}"',
    ),
    LibraryFailure.READ_TIMEOUT: (
        PhaseTimeoutError,
        f'the read timeout passed for "{SHOWN}"',
    ),
    LibraryFailure.WRITE_TIMEOUT: (
        PhaseTimeoutError,
        f'the write timeout passed for "{SHOWN}"',
    ),
    LibraryFailure.POOL_TIMEOUT: (
        PhaseTimeoutError,
        f'the pool timeout passed for "{SHOWN}"',
    ),
    LibraryFailure.TIMEOUT: (PhaseTimeoutError, f'a timeout passed for "{SHOWN}"'),
    LibraryFailure.PROTOCOL: (
        ProtocolError,
        f'the response to "{SHOWN}" broke the HTTP protocol',
    ),
    LibraryFailure.URL: (
        UrlNotAllowedError,
        f'the URL "{SHOWN}" is not allowed: the HTTP library refuses it',
    ),
    LibraryFailure.DEFECT: (
        InternalError,
        'the HTTP library raised {name} for "' + SHOWN + '", which provsnap never'
        " asks of it",
    ),
}


def _bare(kind: type[Exception]) -> Exception:
    # An instance with no text, as some classes need a request and a response
    # to be made through their constructor.
    return kind.__new__(kind)


@pytest.mark.parametrize(
    "kind", sorted(LIBRARY_ERRORS, key=lambda kind: (kind.__module__, kind.__name__))
)
def test_each_library_class_maps_to_its_typed_error(kind: type[Exception]) -> None:
    """The class's meaning fixes the typed error, its whole message, and its data."""
    error = _bare(kind)
    error.args = (f"https://data.rcsb.org/x?api_key={CANARY}",)
    typed = typed_error(error, origin=ORIGIN, shown=SHOWN)
    expected, message = _EXPECTED[LIBRARY_ERRORS[kind]]
    assert type(typed) is expected
    assert str(typed) == message.format(name=kind.__name__)
    assert CANARY not in str(typed)
    if isinstance(typed, NetworkError):
        assert (typed.url, typed.attempts_used, typed.library_error) == (
            SHOWN,
            0,
            kind.__name__,
        )


@pytest.mark.parametrize(
    ("tls_proxy", "whose"),
    [
        (False, "https://data.rcsb.org"),
        (True, "https://data.rcsb.org, or of its proxy,"),
    ],
    ids=["direct", "through-a-tls-proxy"],
)
def test_a_certificate_failure_anywhere_in_the_chain_is_a_tls_failure(
    *, tls_proxy: bool, whose: str
) -> None:
    """The library chains the handshake's exception as a cause, twice over.

    Through a proxy reached over TLS, the proxy's certificate is verified by
    the same context, so the message names it too.
    """
    handshake = ssl.SSLCertVerificationError("certificate verify failed")
    core = httpcore2.ConnectError(handshake)
    core.__cause__ = handshake
    error = httpx2.ConnectError("certificate verify failed")
    error.__cause__ = core
    typed = typed_error(error, origin=ORIGIN, shown=SHOWN, tls_proxy=tls_proxy)
    assert type(typed) is TlsFailedError
    assert str(typed) == f'the certificate of {whose} did not verify for "{SHOWN}"'


@pytest.mark.parametrize(
    "kind", [httpx2.LocalProtocolError, httpcore2.LocalProtocolError]
)
def test_a_local_protocol_error_is_a_defect_of_provsnap_s(
    kind: type[Exception],
) -> None:
    """The library raises it only for what provsnap sent, so it is never retried."""
    typed = typed_error(kind("Illegal header value"), origin=ORIGIN, shown=SHOWN)
    assert type(typed) is InternalError
    assert str(typed) == (
        f'the HTTP library raised LocalProtocolError for "{SHOWN}", which provsnap'
        " never asks of it"
    )


def test_too_many_redirects_is_a_defect_of_provsnap_s() -> None:
    """The library is never allowed to follow a redirect, so it never counts them."""
    typed = typed_error(httpx2.TooManyRedirects("too many"), origin=ORIGIN, shown=SHOWN)
    assert type(typed) is InternalError
    assert str(typed) == (
        f'the HTTP library raised TooManyRedirects for "{SHOWN}", which provsnap'
        " never asks of it"
    )


def test_a_chain_that_loops_ends() -> None:
    """A cause that leads back to itself is read once."""
    first = httpx2.ConnectError("first")
    second = httpcore2.ConnectError("second")
    first.__cause__ = second
    second.__context__ = first
    assert type(typed_error(first, origin=ORIGIN, shown=SHOWN)) is ConnectFailedError


@pytest.mark.parametrize(
    "error",
    [OSError("reset"), ConnectionResetError("reset"), ssl.SSLError("bad record mac")],
    ids=["os", "reset", "ssl"],
)
def test_an_os_error_that_the_library_let_through_is_a_broken_response(
    error: OSError,
) -> None:
    """A socket that breaks after its handshake, with no class of the library."""
    typed = typed_error(error, origin=ORIGIN, shown=SHOWN)
    assert type(typed) is ProtocolError
    assert isinstance(typed, NetworkError)
    assert typed.library_error == type(error).__name__


def test_a_class_that_a_later_release_adds_maps_by_its_base() -> None:
    """A new subclass of a mapped class means what its base means."""

    class LaterReadTimeoutError(httpx2.ReadTimeout):
        pass

    typed = typed_error(LaterReadTimeoutError("later"), origin=ORIGIN, shown=SHOWN)
    assert type(typed) is PhaseTimeoutError
    assert str(typed) == f'the read timeout passed for "{SHOWN}"'


# In an exchange


def _formatted(error: BaseException) -> str:
    return "".join(traceback.format_exception(error))


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("origin", "step", "expected", "message"),
    [
        (
            Origin("main", listening=False),
            Reply(200),
            ConnectFailedError,
            'could not connect to {origin} for "{shown}"',
        ),
        (
            Origin("main"),
            Drop(reset=False),
            ProtocolError,
            'the response to "{shown}" broke the HTTP protocol',
        ),
    ],
    ids=["refused", "dropped"],
)
async def test_a_typed_error_of_an_exchange_chains_nothing(  # noqa: PLR0913 - the two fixtures, and a keyword for each part of a case
    fault_server: StartServer,
    fault_certificates: Certificates,
    *,
    origin: Origin,
    step: Reply | Drop,
    expected: type[ConnectFailedError | ProtocolError],
    message: str,
) -> None:
    """Neither the library's exception nor its text reaches a traceback.

    The error is the one class and the whole message that its case names,
    with the URL redacted, so that no other failure on the way can pass.
    """
    target = f"/x?api_key={CANARY}"
    server = fault_server(
        Scenario(origins=(origin,), routes=(Route("main", "GET", target, (step,)),))
    )
    main = UrlOrigin(LOCALHOST, server.port("main"))
    request = Request(
        method=Method.GET, url=f"{main}{target}", response_class=ResponseClass.FILE
    )
    shown = f"{main}/x?api_key=REDACTED"
    async with HttpTransport(
        [main], environ={}, ca_bundle=fault_certificates.authority
    ) as transport:

        async def send() -> None:
            with anyio.fail_after(HANG_GUARD):
                async with transport.send(request):
                    pass

        error = await expect(expected, message.format(origin=main, shown=shown), send)
    assert error.__cause__ is None
    assert error.__context__ is None
    formatted = _formatted(error)
    assert CANARY not in formatted
    assert "httpx2." not in formatted
    assert "httpcore2." not in formatted


@pytest.mark.anyio
async def test_a_url_that_the_library_will_not_take_is_refused_before_connecting(
    fault_server: StartServer, fault_certificates: Certificates
) -> None:
    """A path longer than the library takes passes the URL rules and goes nowhere."""
    server = fault_server(Scenario(origins=(Origin("main"),)))
    main = UrlOrigin(LOCALHOST, server.port("main"))
    path = "/" + "a" * 70_000
    request = Request(
        method=Method.GET,
        url=f"{main}{path}?api_key={CANARY}",
        response_class=ResponseClass.FILE,
    )
    shown = f"{main}{path}?api_key=REDACTED"
    async with HttpTransport(
        [main], environ={}, ca_bundle=fault_certificates.authority
    ) as transport:
        with raises_exactly(
            UrlNotAllowedError,
            f'the URL "{shown}" is not allowed: the HTTP library refuses it',
        ):
            async with transport.send(request):
                pass
    assert server.connections == ()
