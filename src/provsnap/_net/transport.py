# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The transport: one exchange with one allowlisted origin, over the HTTP library.

This is the only module of provsnap that imports the HTTP library, `httpx2`,
or its network layer, `httpcore2` (ADR 0032). `HttpTransport` implements the
`Transport` port: it sends the one request it is given and hands back the
status, the headers, and the body as served. It follows no redirect,
retries nothing, waits for nothing, and decodes nothing, and it sets every
behavior below itself, relying on no default of the library.

- The client is one `httpx2` client for each transport, HTTP/1.1 only, that
  follows no redirect. It keeps `trust_env` on, as ADR 0032 words it, and
  is given a default transport of its own that refuses every request. A
  client that is given a transport reads no proxy setting from the
  environment, so the only mounts are provsnap's (ADR 0071).
- The environment is an argument: `SSL_CERT_FILE`, `SSL_CERT_DIR`, and the
  proxy variables are read from the mapping that the transport is built
  with, never from the process.
- The first layer applies the URL rules of `provsnap._net.urls` to every
  request, against the origins the transport was built for, and the
  request goes out with the URL rebuilt from the parsed parts as
  components, never as one string. The second layer is a request hook that
  refuses any request whose scheme, host, and port, as the library reads
  them, are not an allowlisted origin, before a connection opens; the
  refusing default transport is part of it.
- Each allowlisted origin has its own mounted transport, whose connection
  limits are its limit group's connection cap, and whose proxy is the one
  that `proxy_for` resolves from the environment. A proxy's user-info goes
  to the library apart from its URL.
- TLS uses one explicit `ssl.SSLContext`, whose trusted certificates this
  module loads itself: the files that `SSL_CERT_FILE` and `SSL_CERT_DIR`
  name, or else the platform's store, and an added CA bundle on top. It
  never lets OpenSSL read the process environment, and a setting that
  cannot be loaded is a usage error, `env.setting_unusable`, when the
  transport is built.
  Certificate and hostname verification are never switched off.
- The timeouts of all four phases come from the request's limit group.
- The headers of a request are exactly `Host`, the identifying header of
  ADR 0034, `Accept-Encoding`, the caller's headers, the credential, and a
  `Content-Length` on a POST. Only an API request to an API host without a
  `Range` asks for `gzip`; every other asks for `identity`, and a response
  in any encoding that was not asked for is refused before a byte of its
  body is handed on.
- A body is read only through the library's raw reader and handed on as
  served. Every response is closed here, in a shielded scope, on every
  path out.
- The cookie jar takes no cookie and returns none, and a caller cannot set
  a `Cookie` header.
- Every exception of the library maps to one typed error of
  `provsnap._net.errors` (`LIBRARY_ERRORS`). A typed error holds the URL in
  redacted form and the library class's name as data, and chains nothing.
- While a transport is open, a filter on the library's loggers rewrites the
  URL in an `httpx2` record about one of provsnap's origins to its redacted
  form (ADR 0065). It also drops the `httpcore2` debug records of
  provsnap's own exchanges, which print every response header as received.
"""

import contextlib
import contextvars
import http.cookiejar
import logging
import os
import re
import ssl
import sys
import threading
from collections import Counter
from collections.abc import AsyncGenerator, Collection, Generator, Iterable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from enum import Enum, auto
from pathlib import Path
from types import TracebackType
from typing import Self, cast, override

import anyio
import httpcore2
import httpx2
from pydantic import TypeAdapter, ValidationError

import provsnap
from provsnap._core.errors import InternalError, ProvsnapError
from provsnap._net.errors import (
    ConnectFailedError,
    EncodingRefusedError,
    PhaseTimeoutError,
    ProtocolError,
    RedactedUrl,
    SecondLayerRefusedError,
    SettingUnusableError,
    TlsFailedError,
    UrlNotAllowedError,
)
from provsnap._net.events import (
    DEFAULT_CONTACT,
    Contact,
    ProxyInUse,
    TransportInfo,
    TrustSource,
)
from provsnap._net.policy import POLICIES, HostKind, PolicyTable, Timeouts
from provsnap._net.urls import (
    DEFAULT_PORT,
    SCHEME,
    ParsedUrl,
    ProxyScheme,
    ProxyUrl,
    UrlOrigin,
    is_hostname,
    parse_proxy,
    parse_url,
    redact_url,
)
from provsnap._ports import (
    ContentEncoding,
    Headers,
    Method,
    Request,
    Response,
    ResponseClass,
)

HOME = "https://github.com/scienting/provsnap"
"""The project's address, which the identifying header names."""

LIBRARY = "httpx2"
"""The name of the HTTP library, as the `opened` event records it."""

PROXY_VARIABLES = (("https_proxy", "HTTPS_PROXY"), ("all_proxy", "ALL_PROXY"))
"""The variables that name a proxy for an `https` origin, in the order they
are read, each lowercase name before its uppercase twin (ADR 0071)."""

NO_PROXY_VARIABLES = ("no_proxy", "NO_PROXY")
"""The variables that name the hosts reached directly, lowercase first."""

SSL_CERT_FILE = "SSL_CERT_FILE"
"""The variable that names a file of trusted certificates."""

SSL_CERT_DIR = "SSL_CERT_DIR"
"""The variable that names a directory of trusted certificates."""

# The one place in provsnap that names the identifying header of ADR 0034.
_IDENTIFYING = "User-Agent"
_MIN_STATUS = 100
_MAX_STATUS = 599
_CONTACT_RULE: TypeAdapter[str] = TypeAdapter(Contact)
_BAD_CONTACT = (
    "the contact must be 1 to 128 printable ASCII characters with no parenthesis,"
    " semicolon, or backslash"
)
_NOT_REACHABLE = "its origin is not one that this transport may reach"
_NOT_MOUNTED = "no mounted transport serves its origin"
_LIBRARY_REFUSES = "the HTTP library refuses it"
_ADDED_BUNDLE = "the added CA bundle"
_NO_FILE = "it names no file that can be read"
_NO_CERTIFICATE = "it holds no certificate that loads"
_NO_DIRECTORY = "it names no directory that can be read"
_BAD_ENTRY = "a certificate file in it does not load"
# The files of a directory that OpenSSL looks up by a certificate's hash, or
# by a revocation list's, as `c_rehash` names them.
_HASHED = re.compile(r"[0-9a-f]{8}\.r?[0-9]+")

_OWN_EXCHANGE: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "provsnap_own_exchange", default=False
)
"""Set while this module runs the library for one of provsnap's exchanges, so
that the log filter drops only those exchanges' debug records."""


class LibraryFailure(Enum):
    """What an exception of the HTTP library means, which fixes its typed error."""

    CONNECT = auto()
    """No connection to the origin: `ConnectFailedError`, or `TlsFailedError`
    when a certificate did not verify."""

    CONNECT_TIMEOUT = auto()
    """The connect phase timed out: `PhaseTimeoutError`."""

    READ_TIMEOUT = auto()
    """The read phase timed out: `PhaseTimeoutError`."""

    WRITE_TIMEOUT = auto()
    """The write phase timed out: `PhaseTimeoutError`."""

    POOL_TIMEOUT = auto()
    """The wait for a pooled connection timed out: `PhaseTimeoutError`."""

    TIMEOUT = auto()
    """A timeout of no stated phase: `PhaseTimeoutError`."""

    PROTOCOL = auto()
    """A connection that broke, or a response that is malformed or cut short:
    `ProtocolError`."""

    URL = auto()
    """A URL that the library will not send: `UrlNotAllowedError`."""

    DEFECT = auto()
    """A misuse of the library that provsnap never makes: `InternalError`."""


LIBRARY_ERRORS: Mapping[type[Exception], LibraryFailure] = {
    httpx2.HTTPError: LibraryFailure.PROTOCOL,
    httpx2.RequestError: LibraryFailure.PROTOCOL,
    httpx2.TransportError: LibraryFailure.PROTOCOL,
    httpx2.TimeoutException: LibraryFailure.TIMEOUT,
    httpx2.ConnectTimeout: LibraryFailure.CONNECT_TIMEOUT,
    httpx2.ReadTimeout: LibraryFailure.READ_TIMEOUT,
    httpx2.WriteTimeout: LibraryFailure.WRITE_TIMEOUT,
    httpx2.PoolTimeout: LibraryFailure.POOL_TIMEOUT,
    httpx2.NetworkError: LibraryFailure.PROTOCOL,
    httpx2.ConnectError: LibraryFailure.CONNECT,
    httpx2.ReadError: LibraryFailure.PROTOCOL,
    httpx2.WriteError: LibraryFailure.PROTOCOL,
    httpx2.CloseError: LibraryFailure.PROTOCOL,
    httpx2.ProtocolError: LibraryFailure.PROTOCOL,
    httpx2.LocalProtocolError: LibraryFailure.DEFECT,
    httpx2.RemoteProtocolError: LibraryFailure.PROTOCOL,
    httpx2.ProxyError: LibraryFailure.CONNECT,
    httpx2.UnsupportedProtocol: LibraryFailure.URL,
    httpx2.DecodingError: LibraryFailure.DEFECT,
    httpx2.TooManyRedirects: LibraryFailure.DEFECT,
    httpx2.HTTPStatusError: LibraryFailure.DEFECT,
    httpx2.SSEError: LibraryFailure.DEFECT,
    httpx2.InvalidURL: LibraryFailure.URL,
    httpx2.CookieConflict: LibraryFailure.DEFECT,
    httpx2.StreamError: LibraryFailure.DEFECT,
    httpx2.StreamConsumed: LibraryFailure.DEFECT,
    httpx2.StreamClosed: LibraryFailure.DEFECT,
    httpx2.ResponseNotRead: LibraryFailure.DEFECT,
    httpx2.RequestNotRead: LibraryFailure.DEFECT,
    httpcore2.ConnectionNotAvailable: LibraryFailure.CONNECT,
    httpcore2.ProxyError: LibraryFailure.CONNECT,
    httpcore2.UnsupportedProtocol: LibraryFailure.URL,
    httpcore2.ProtocolError: LibraryFailure.PROTOCOL,
    httpcore2.LocalProtocolError: LibraryFailure.DEFECT,
    httpcore2.RemoteProtocolError: LibraryFailure.PROTOCOL,
    httpcore2.TimeoutException: LibraryFailure.TIMEOUT,
    httpcore2.ConnectTimeout: LibraryFailure.CONNECT_TIMEOUT,
    httpcore2.ReadTimeout: LibraryFailure.READ_TIMEOUT,
    httpcore2.WriteTimeout: LibraryFailure.WRITE_TIMEOUT,
    httpcore2.PoolTimeout: LibraryFailure.POOL_TIMEOUT,
    httpcore2.NetworkError: LibraryFailure.PROTOCOL,
    httpcore2.ConnectError: LibraryFailure.CONNECT,
    httpcore2.ReadError: LibraryFailure.PROTOCOL,
    httpcore2.WriteError: LibraryFailure.PROTOCOL,
}
"""What each exception class of `httpx2` and `httpcore2` means, by its class.

The table names every class, the base classes among them, so that a test
can walk the installed library and fail on a class it lacks. An exception
of a class that a later release adds is read by its nearest base class
here. A connection that breaks after the request is sent, before a whole
response head or in the middle of a body, is a malformed response, so
`ReadError` and `WriteError` are protocol errors. A proxy that will not
open a tunnel leaves no connection to the origin.

The library raises `LocalProtocolError` only for what provsnap sent, such as
a header value that HTTP forbids, so it is a defect of provsnap's, never an
upstream error to retry. `TooManyRedirects` is one too, since the library
is never allowed to follow a redirect.
"""

_PHASES = {
    LibraryFailure.CONNECT_TIMEOUT: "connect",
    LibraryFailure.READ_TIMEOUT: "read",
    LibraryFailure.WRITE_TIMEOUT: "write",
    LibraryFailure.POOL_TIMEOUT: "pool",
}

# An `OSError`, `ssl.SSLError` among them, can pass through the library with
# no mapping, from a socket that breaks after its handshake.
_CAUGHT: tuple[type[Exception], ...] = (*LIBRARY_ERRORS, OSError)


def typed_error(  # noqa: PLR0911 - a return for each kind of failure
    error: Exception,
    *,
    origin: UrlOrigin,
    shown: RedactedUrl,
    tls_proxy: bool = False,
) -> ProvsnapError:
    """Return the typed error that stands for an exception of the HTTP library.

    The typed error holds the URL in redacted form, the name of the
    exception's class as data, and no count of attempts, which the polite
    client adds. It holds nothing of the exception's text and chains nothing,
    since that text may hold the whole URL.

    Args:
        error: The exception, of a class of `LIBRARY_ERRORS`, of a subclass
            of one, or an `OSError` that passed through the library.
        origin: The origin of the request.
        shown: The request's URL in redacted form.
        tls_proxy: Whether the request goes through a proxy reached over TLS,
            whose certificate the same context verifies.

    Returns:
        The typed error. A certificate that did not verify, anywhere in the
        exception's chain, is `TlsFailedError`, whose message names the
        proxy too when the request goes through one reached over TLS.
    """
    name = type(error).__name__
    failure = _failure(error)
    if _certificate_failed(error):
        whose = f"{origin}, or of its proxy," if tls_proxy else str(origin)
        msg = f'the certificate of {whose} did not verify for "{shown}"'
        return TlsFailedError(msg, url=shown, library_error=name)
    match failure:
        case LibraryFailure.CONNECT:
            msg = f'could not connect to {origin} for "{shown}"'
            return ConnectFailedError(msg, url=shown, library_error=name)
        case LibraryFailure.TIMEOUT:
            msg = f'a timeout passed for "{shown}"'
            return PhaseTimeoutError(msg, url=shown, library_error=name)
        case (
            LibraryFailure.CONNECT_TIMEOUT
            | LibraryFailure.READ_TIMEOUT
            | LibraryFailure.WRITE_TIMEOUT
            | LibraryFailure.POOL_TIMEOUT
        ):
            msg = f'the {_PHASES[failure]} timeout passed for "{shown}"'
            return PhaseTimeoutError(msg, url=shown, library_error=name)
        case LibraryFailure.URL:
            msg = f'the URL "{shown}" is not allowed: {_LIBRARY_REFUSES}'
            return UrlNotAllowedError(msg, url=shown, library_error=name)
        case LibraryFailure.DEFECT:
            msg = (
                f'the HTTP library raised {name} for "{shown}", which provsnap never'
                " asks of it"
            )
            return InternalError(msg)
    # What is left is a connection that broke, or a malformed response.
    return _broken(shown, library_error=name)


def _failure(error: Exception) -> LibraryFailure:
    # The nearest class of the exception that the table names; an `OSError`
    # that the library let through is a connection that broke.
    for kind in type(error).__mro__:
        failure = LIBRARY_ERRORS.get(kind)
        if failure is not None:
            return failure
    return LibraryFailure.PROTOCOL


def _certificate_failed(error: BaseException) -> bool:
    # The library chains the exception of the TLS handshake as a cause.
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        if isinstance(current, ssl.SSLCertVerificationError):
            return True
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False


def _broken(shown: RedactedUrl, *, library_error: str | None = None) -> ProtocolError:
    msg = f'the response to "{shown}" broke the HTTP protocol'
    return ProtocolError(msg, url=shown, library_error=library_error)


def proxy_for(origin: UrlOrigin, environ: Mapping[str, str]) -> ProxyUrl | None:
    """Return the proxy that the environment names for an origin, if any.

    The variables are read from `environ` alone, never from a system proxy
    configuration (ADR 0071):

    - The proxy is named by `https_proxy`, then `HTTPS_PROXY`, then
      `all_proxy`, then `ALL_PROXY`. A lowercase variable that is set and
      empty names no proxy and hides its uppercase twin, as in Python's
      standard library; an uppercase one that is empty is ignored.
    - Its value is parsed by `provsnap._net.urls.parse_proxy`, whatever the
      exclusions below say, so a value that cannot be used always fails.
    - The hosts reached directly are named by `no_proxy`, or else
      `NO_PROXY`, by the same rule for an empty value, as a list split at
      commas. An entry applies to the origin when it is `*`, the host
      itself, or a suffix of the host at a dot, with or without a leading
      dot, compared without regard to case. An entry with a port applies to
      that port alone. An entry that is an address or a network never
      applies, since an origin's host is a name: it holds no `:`, `[`, or
      `/`, and its last label is not a number.

    Args:
        origin: The origin.
        environ: The environment.

    Returns:
        The proxy, or `None` when no variable names one or an exclusion
        applies to the origin.

    Raises:
        SettingUnusableError: If the variable's value is not a proxy URL that
            provsnap can use. The message names the variable and holds no
            part of the value.
    """
    named = _first_set(environ, PROXY_VARIABLES)
    if named is None:
        return None
    source, value = named
    proxy = parse_proxy(value, source=source)
    excluded = _first_set(environ, (NO_PROXY_VARIABLES,))
    if excluded is not None and any(
        _excludes(entry, origin) for entry in excluded[1].split(",")
    ):
        return None
    return proxy


def _first_set(
    environ: Mapping[str, str], pairs: Iterable[tuple[str, str]]
) -> tuple[str, str] | None:
    # The first pair of variables that names something, with the name of the
    # one that does.
    for lower, upper in pairs:
        if lower in environ:
            if environ[lower]:
                return lower, environ[lower]
            continue
        if environ.get(upper, ""):
            return upper, environ[upper]
    return None


def _excludes(entry: str, origin: UrlOrigin) -> bool:
    text = entry.strip().lower()
    if text == "*":
        return True
    host, colon, port_text = text.rpartition(":")
    if not (colon and port_text.isascii() and port_text.isdigit()):
        host, port_text = text, ""
    host = host.removeprefix(".")
    if not host or (port_text and int(port_text) != origin.port):
        return False
    return origin.host == host or origin.host.endswith(f".{host}")


def trust_source(environ: Mapping[str, str], *, platform: str) -> TrustSource:
    """Return where the certificates that a transport trusts come from.

    A variable that is set and not empty replaces the platform's store, and
    when both are set both are loaded, as in OpenSSL. Without either, the
    store is `truststore` on macOS, and elsewhere the file and directory
    compiled into OpenSSL.

    Args:
        environ: The environment.
        platform: The platform, as `sys.platform` names it.

    Returns:
        The source.
    """
    file = bool(environ.get(SSL_CERT_FILE))
    directory = bool(environ.get(SSL_CERT_DIR))
    if file and directory:
        return TrustSource.SSL_CERT_FILE_AND_DIR
    if file:
        return TrustSource.SSL_CERT_FILE
    if directory:
        return TrustSource.SSL_CERT_DIR
    if platform == "darwin":
        return TrustSource.TRUSTSTORE
    return TrustSource.OPENSSL_DEFAULT


def ssl_context(
    environ: Mapping[str, str], ca_bundle: Path | None, *, platform: str
) -> tuple[ssl.SSLContext, TrustSource]:
    """Build the TLS context of a transport, loading every store itself.

    No call here lets OpenSSL read `SSL_CERT_FILE` or `SSL_CERT_DIR` from the
    process: the context is made bare, and the files are loaded by name.
    The default store of OpenSSL is the pair of paths compiled into it, each
    loaded when it exists, and nothing else. The added bundle is loaded on
    top of whichever store is in force.

    The variables and the added bundle are the user's settings, so one that
    cannot be loaded is a usage error, `env.setting_unusable`, which names
    the setting and nothing of its value. `SSL_CERT_DIR` is read as OpenSSL
    reads it, as a list of directories separated as in `PATH`, with empty
    entries skipped. Each directory is checked file by file, for each file
    that OpenSSL would look up by a certificate's hash, since OpenSSL itself
    reads them only when a handshake asks.

    Args:
        environ: The environment, which alone says which store is in force.
        ca_bundle: A file of certificates to trust as well, or `None`.
        platform: The platform, as `sys.platform` names it.

    Returns:
        The context, which verifies every certificate and hostname, and the
        source of the store in force.

    Raises:
        SettingUnusableError: If `SSL_CERT_FILE` or the added bundle names no
            file that can be read or one that holds no certificate that
            loads, or if `SSL_CERT_DIR` names a directory that cannot be read
            or that holds a certificate file that does not load.
    """
    source = trust_source(environ, platform=platform)
    if source is TrustSource.TRUSTSTORE:
        import truststore  # noqa: PLC0415 - imported on macOS alone

        # A subclass of `ssl.SSLContext` whose base the type checker cannot see.
        context = cast("ssl.SSLContext", truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT))
    elif source is TrustSource.OPENSSL_DEFAULT:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        paths = ssl.get_default_verify_paths()
        cafile = paths.openssl_cafile if Path(paths.openssl_cafile).is_file() else None
        capath = paths.openssl_capath if Path(paths.openssl_capath).is_dir() else None
        if cafile is not None or capath is not None:
            context.load_verify_locations(cafile=cafile, capath=capath)
    else:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        if file := environ.get(SSL_CERT_FILE, ""):
            _load_file(context, file, source=SSL_CERT_FILE)
        if directory := environ.get(SSL_CERT_DIR, ""):
            _load_directory(context, directory)
    if ca_bundle is not None:
        _load_file(context, ca_bundle, source=_ADDED_BUNDLE)
    context.verify_mode = ssl.CERT_REQUIRED
    context.check_hostname = True
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context, source


def _load_file(context: ssl.SSLContext, path: str | Path, *, source: str) -> None:
    # The error is raised outside the handler, so that the library's text,
    # which may name the path, is not even its context.
    try:
        context.load_verify_locations(cafile=path)
    except ssl.SSLError:
        reason = _NO_CERTIFICATE
    except OSError:
        reason = _NO_FILE
    else:
        return
    raise _unusable(source, reason)


def _load_directory(context: ssl.SSLContext, value: str) -> None:
    # OpenSSL reads the value as a list of directories split as `PATH` is,
    # skipping empty entries, so each is checked here and the value goes to
    # OpenSSL whole.
    for directory in value.split(os.pathsep):
        reason = _directory_problem(directory) if directory else None
        if reason is not None:
            raise _unusable(SSL_CERT_DIR, reason)
    context.load_verify_locations(capath=value)


def _directory_problem(directory: str) -> str | None:
    # OpenSSL reads a directory's files only as a handshake looks them up by
    # hash, so each is loaded once here to find one that cannot be.
    try:
        named = sorted(
            entry
            for entry in Path(directory).iterdir()
            if _HASHED.fullmatch(entry.name)
        )
    except OSError:
        return _NO_DIRECTORY
    probe = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    for entry in named:
        try:
            probe.load_verify_locations(cafile=entry)
        except OSError:
            return _BAD_ENTRY
    return None


def _unusable(source: str, reason: str) -> SettingUnusableError:
    msg = f"the certificates in {source} cannot be used: {reason}"
    return SettingUnusableError(msg)


def proxy_url(proxy: ProxyUrl) -> httpx2.URL:
    """Return a proxy's URL for the HTTP library, built from its parts.

    The library parses no string of the user's, so the environment's proxy
    URL never enters its cache of parsed URLs (ADR 0065), and the URL holds
    no user-info.

    Args:
        proxy: The proxy.

    Returns:
        The scheme, the host, in brackets when it is an IPv6 address, and the
        port.
    """
    host = f"[{proxy.host}]" if ":" in proxy.host else proxy.host
    return httpx2.URL(scheme=proxy.scheme.value, host=host, port=proxy.port)


def user_agent(contact: str) -> str:
    """Return the identifying header's value (ADR 0034).

    Args:
        contact: The contact, which the caller has checked.

    Returns:
        `provsnap/<version> (+https://github.com/scienting/provsnap; <contact>)`.
    """
    return f"provsnap/{provsnap.__version__} (+{HOME}; {contact})"


def _checked_contact(contact: str | None) -> str:
    chosen = DEFAULT_CONTACT if contact is None else contact
    try:
        _CONTACT_RULE.validate_python(chosen, strict=True)
    except ValidationError:
        valid = False
    else:
        valid = True
    if not valid:
        raise InternalError(_BAD_CONTACT)
    return chosen


@contextmanager
def _marked() -> Generator[None]:
    # Marks the code that runs the library for provsnap's own exchange.
    token = _OWN_EXCHANGE.set(True)
    try:
        yield
    finally:
        _OWN_EXCHANGE.reset(token)


class _LibraryLogFilter(logging.Filter):
    """The filter on the HTTP library's loggers (ADR 0065).

    It is attached when the first transport of the process opens, to the
    `httpx2` logger and to every logger that exists under `httpcore2` at that
    moment, since a logger's filter does not see its children's records. It
    is removed when the last transport closes. It is safe across threads, and
    it never raises: a record that it cannot read is dropped.
    """

    def __init__(self) -> None:
        """Make the filter, attached nowhere."""
        super().__init__()
        self._lock = threading.Lock()
        self._open = 0
        self._loggers: tuple[logging.Logger, ...] = ()
        self._entries: Counter[tuple[UrlOrigin, frozenset[str]]] = Counter()
        self._safe: Mapping[UrlOrigin, frozenset[str]] = {}

    def attach(self, origins: Mapping[UrlOrigin, frozenset[str]]) -> None:
        """Count one more open transport, and redact for its origins.

        Args:
            origins: The transport's origins, each with the query parameters
                that its policy marks safe.
        """
        with self._lock:
            self._entries.update(origins.items())
            self._rebuild()
            if self._open == 0:
                self._loggers = _library_loggers()
                for logger in self._loggers:
                    logger.addFilter(self)
            self._open += 1

    def detach(self, origins: Mapping[UrlOrigin, frozenset[str]]) -> None:
        """Count one fewer open transport, and stop redacting for its origins.

        Args:
            origins: What the transport attached with.
        """
        with self._lock:
            self._entries.subtract(origins.items())
            self._entries = +self._entries
            self._rebuild()
            self._open -= 1
            if self._open == 0:
                for logger in self._loggers:
                    logger.removeFilter(self)
                self._loggers = ()

    @override
    def filter(self, record: logging.LogRecord) -> bool:
        """Redact or drop one record.

        Args:
            record: The record.

        Returns:
            Whether the record goes on: not when it is a debug record of
            `httpcore2` written during one of provsnap's exchanges, or when it
            cannot be read.
        """
        try:
            if record.name == "httpcore2" or record.name.startswith("httpcore2."):
                return not (_OWN_EXCHANGE.get() and record.levelno <= logging.DEBUG)
            safe = self._safe
            # A record's arguments are a mapping, or else a tuple, perhaps empty.
            args = record.args
            if isinstance(args, Mapping):
                record.args = {
                    key: _redacted(value, safe) for key, value in args.items()
                }
            else:
                record.args = tuple(_redacted(value, safe) for value in args or ())
        except Exception:  # noqa: BLE001 - a filter that raised would break the caller's logging, so a record it cannot read is dropped
            return False
        return True

    def _rebuild(self) -> None:
        # An origin that two transports list keeps only the parameters that
        # both mark safe.
        safe: dict[UrlOrigin, frozenset[str]] = {}
        for origin, params in self._entries:
            safe[origin] = safe[origin] & params if origin in safe else params
        self._safe = safe


def _library_loggers() -> tuple[logging.Logger, ...]:
    # A logger that a later release adds under `httpcore2` is found too.
    known = tuple(logging.Logger.manager.loggerDict.items())
    found = sorted(
        name
        for name, logger in known
        if isinstance(logger, logging.Logger)
        and (name == "httpcore2" or name.startswith("httpcore2."))
    )
    return (logging.getLogger("httpx2"), *(logging.getLogger(name) for name in found))


def _redacted(value: object, safe: Mapping[UrlOrigin, frozenset[str]]) -> object:
    # A URL of the library about one of provsnap's origins, as provsnap writes
    # it; anything else as it is.
    if not isinstance(value, httpx2.URL):
        return value
    origin = _library_origin(value)
    if origin is None or origin not in safe:
        return value
    target = value.raw_path.decode("ascii", errors="replace")
    return redact_url(f"{origin}{target}", safe[origin])


def _library_origin(url: httpx2.URL) -> UrlOrigin | None:
    # The origin of a URL as the library sends it, if it can be one of
    # provsnap's: `https`, and a host that is a name. The host is read in the
    # ASCII form that goes on the wire and that the mounts match, since the
    # decoded form turns an `xn--` label into Unicode. The library leaves the
    # default port out.
    host = url.raw_host.decode("ascii", errors="replace")
    if url.scheme != SCHEME or not is_hostname(host):
        return None
    return UrlOrigin(host, DEFAULT_PORT if url.port is None else url.port)


_LOG_FILTER = _LibraryLogFilter()


class _RefusingTransport(httpx2.AsyncBaseTransport):
    """The client's default transport, which no allowlisted origin reaches.

    Only a request whose URL no mount serves gets here, and the request hook
    refuses every such request first, so it is the second layer's backstop.
    """

    @override
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        """Refuse the request.

        Args:
            request: The request.

        Raises:
            SecondLayerRefusedError: Always.
        """
        raise _second_layer_refusal(request, _NOT_MOUNTED)


def _second_layer_refusal(
    request: httpx2.Request, reason: str
) -> SecondLayerRefusedError:
    # The URL as the library reads it, as text that provsnap's redactor
    # parses; the library parses nothing here.
    shown = redact_url(str(request.url))
    msg = f'the second layer refused "{shown}": {reason}'
    return SecondLayerRefusedError(msg, url=shown)


@dataclass(frozen=True, slots=True)
class _Sent:
    """A request as the transport sends it.

    Its `repr` leaves out the URL and the library's request, whose own `repr`
    holds the whole URL, query values included.
    """

    origin: UrlOrigin
    shown: RedactedUrl
    url: str = field(repr=False)
    request: httpx2.Request = field(repr=False)
    gzip: bool
    grace: float
    tls_proxy: bool

    def error(self, raised: Exception) -> ProvsnapError:
        """Return the typed error that stands for an exception of the library.

        Args:
            raised: The exception.

        Returns:
            The typed error, as `typed_error` gives it.
        """
        return typed_error(
            raised, origin=self.origin, shown=self.shown, tls_proxy=self.tls_proxy
        )


class _State(Enum):
    NEW = auto()
    OPEN = auto()
    CLOSED = auto()


class HttpTransport:
    """The `Transport` port over the HTTP library.

    Build it, then use it as an async context manager: it can send requests
    only while it is open. It is built with what the code that composes
    provsnap's parts knows: the origins it may reach, their policies, the
    environment, the contact, and an added CA bundle.

    Attributes:
        info: What the transport reports about itself, which the code that
            composes the transport and the polite client hands to the client
            for its `opened` event.
    """

    def __init__(
        self,
        origins: Collection[UrlOrigin],
        *,
        environ: Mapping[str, str],
        policies: PolicyTable = POLICIES,
        contact: str | None = None,
        ca_bundle: Path | None = None,
    ) -> None:
        """Build the transport, which opens no connection yet.

        Args:
            origins: The origins it may reach.
            environ: The environment, the one source of `SSL_CERT_FILE`,
                `SSL_CERT_DIR`, and the proxy variables.
            policies: The policies, which give each origin's limit group.
            contact: The contact that the identifying header carries;
                `DEFAULT_CONTACT` when `None`.
            ca_bundle: A file of certificates to trust as well as the store
                in force, or `None`.

        Raises:
            InternalError: If the contact is not 1 to 128 printable ASCII
                characters without a parenthesis, semicolon, or backslash,
                which its caller checks first.
            SettingUnusableError: If a proxy variable's value is not a proxy
                URL that provsnap can use, or if `SSL_CERT_FILE`,
                `SSL_CERT_DIR`, or the added bundle cannot be loaded as
                certificates.
        """
        chosen = _checked_contact(contact)
        self._origins = frozenset(origins)
        self._policies = policies
        self._user_agent = user_agent(chosen)
        context, source = ssl_context(environ, ca_bundle, platform=sys.platform)
        mounts: dict[str, httpx2.AsyncBaseTransport | None] = {}
        proxies: list[ProxyInUse] = []
        tls_proxied: set[UrlOrigin] = set()
        for origin in sorted(self._origins, key=lambda item: (item.host, item.port)):
            proxy = proxy_for(origin, environ)
            mounts[str(origin)] = self._mount(origin, context, proxy)
            if proxy is not None:
                proxies.append(ProxyInUse(origin=str(origin), proxy_host=proxy.host))
                if proxy.scheme is ProxyScheme.HTTPS:
                    tls_proxied.add(origin)
        self._tls_proxied = frozenset(tls_proxied)
        self.info = TransportInfo(
            contact=chosen,
            default_contact=chosen == DEFAULT_CONTACT,
            trust_source=source,
            ca_bundle_added=ca_bundle is not None,
            proxies=tuple(proxies),
            library=LIBRARY,
            library_version=httpx2.__version__,
        )
        self._safe = {
            origin: policies.group_for(origin).safe_params for origin in self._origins
        }
        self._grace = max(
            (
                policies.group_for(origin).numbers.close_grace
                for origin in self._origins
            ),
            default=policies.default.numbers.close_grace,
        )
        self._state = _State.NEW
        self._client = httpx2.AsyncClient(
            # A jar whose policy allows no domain takes no cookie and returns
            # none.
            cookies=http.cookiejar.CookieJar(
                http.cookiejar.DefaultCookiePolicy(allowed_domains=())
            ),
            timeout=_timeout(policies.default.numbers.timeouts),
            follow_redirects=False,
            max_redirects=0,
            event_hooks={"request": [self._second_layer], "response": []},
            mounts=mounts,
            transport=_RefusingTransport(),
            trust_env=True,
            http1=True,
            http2=False,
        )

    def _mount(
        self, origin: UrlOrigin, context: ssl.SSLContext, proxy: ProxyUrl | None
    ) -> httpx2.AsyncHTTPTransport:
        group = self._policies.group_for(origin)
        # The connection cap is the group's, so that a request that the
        # client admitted never waits for a connection.
        limits = httpx2.Limits(
            max_connections=group.connections,
            max_keepalive_connections=group.connections,
            keepalive_expiry=group.numbers.keepalive_expiry,
        )
        return httpx2.AsyncHTTPTransport(
            verify=context,
            cert=None,
            # Given a context, a mounted transport reads no environment either
            # way; with this off, it never could.
            trust_env=False,
            http1=True,
            http2=False,
            limits=limits,
            proxy=None if proxy is None else self._library_proxy(proxy, context),
            uds=None,
            local_address=None,
            retries=0,
            socket_options=None,
        )

    def _library_proxy(self, proxy: ProxyUrl, context: ssl.SSLContext) -> httpx2.Proxy:
        # The credentials go to the library apart from the URL. A proxy
        # reached over TLS trusts what the origins trust; the library would
        # otherwise read the process environment for it. The tunnel's request
        # carries the identifying header too.
        credentials = proxy.credentials
        auth = (
            None
            if credentials is None
            else (credentials.username, credentials.password or "")
        )
        return httpx2.Proxy(
            proxy_url(proxy),
            ssl_context=context if proxy.scheme is ProxyScheme.HTTPS else None,
            auth=auth,
            headers=[(_IDENTIFYING.encode("ascii"), self._user_agent.encode("ascii"))],
        )

    async def __aenter__(self) -> Self:
        """Open the transport, and the log filter with it.

        Returns:
            The transport.

        Raises:
            InternalError: If it was opened before.
        """
        if self._state is not _State.NEW:
            msg = "a transport is opened once"
            raise InternalError(msg)
        await self._client.__aenter__()
        _LOG_FILTER.attach(self._safe)
        self._state = _State.OPEN
        return self

    async def __aexit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close every connection, in a shielded scope, and the log filter.

        Args:
            kind: The class of what the block raised, or `None`.
            error: What it raised, or `None`.
            traceback: Its traceback, or `None`.

        Raises:
            InternalError: If the transport is not open, as when it is closed
                twice, which would leave the log filter's count of open
                transports wrong.
        """
        if self._state is not _State.OPEN:
            msg = "a transport is closed once, and only after it opens"
            raise InternalError(msg)
        self._state = _State.CLOSED
        try:
            # Whatever closing raises, the connections are dropped, and the
            # outcome of the block stands.
            with (
                anyio.move_on_after(self._grace, shield=True),
                _marked(),
                contextlib.suppress(*_CAUGHT),
            ):
                await self._client.aclose()
        finally:
            _LOG_FILTER.detach(self._safe)

    def send(self, request: Request) -> AbstractAsyncContextManager[Response]:
        """Send one request.

        Args:
            request: The request.

        Returns:
            A context that yields the response once its head has arrived, and
            closes it, releasing its connection, when it exits. Before any
            exchange, entering it raises `UrlNotAllowedError` for a URL that
            the URL rules refuse, for an origin this transport was not built
            for, or for a credential bound to another origin. It raises
            `InternalError` for a credential sent as the identifying header.
            Every failure of the exchange is a typed error of
            `provsnap._net.errors`, with no count of attempts.
        """
        return self._exchange(request)

    @asynccontextmanager
    async def _exchange(self, request: Request) -> AsyncGenerator[Response]:
        if self._state is not _State.OPEN:
            msg = "a transport sends requests only while it is open"
            raise InternalError(msg)
        sent = self._prepare(request)
        response = await self._start(sent)
        body = _Body(response, sent)
        try:
            encoding = _accepted(response, sent)
            yield Response(
                status=response.status_code,
                headers=_headers(response),
                content_encoding=encoding,
                body=body,
                attempts_used=1,
                url=sent.url,
            )
        finally:
            await body.close(sent.grace)

    def _first_layer(self, url: str) -> ParsedUrl:
        return parse_url(url, self._origins)

    async def _second_layer(self, request: httpx2.Request) -> None:
        # The request hook, which the library awaits before it connects.
        if _library_origin(request.url) not in self._origins:
            raise _second_layer_refusal(request, _NOT_REACHABLE)

    def _prepare(self, request: Request) -> _Sent:
        parsed = self._first_layer(request.url)
        group = self._policies.group_for(parsed.origin)
        host = self._policies.host_for(parsed.origin)
        shown = redact_url(parsed, group.safe_params)
        gzip = (
            request.response_class is ResponseClass.API
            and host.kind is HostKind.API
            and "range" not in request.headers
        )
        fields = [
            ("Host", parsed.origin.authority),
            (_IDENTIFYING, self._user_agent),
            ("Accept-Encoding", "gzip" if gzip else "identity"),
            *request.headers,
        ]
        credential = request.credential
        if credential is not None:
            if credential.origin != parsed.origin:
                msg = (
                    f"the credential for {credential.origin} may not be sent to"
                    f' "{shown}"'
                )
                raise UrlNotAllowedError(msg, url=shown)
            if credential.header.lower() == _IDENTIFYING.lower():
                msg = (
                    "a credential may not be sent as the identifying header, which the"
                    " transport sets"
                )
                raise InternalError(msg)
            fields.append((credential.header, credential.secret))
        body = None
        if request.method is Method.POST:
            body = request.body or b""
            fields.append(("Content-Length", str(len(body))))
        try:
            library_request = httpx2.Request(
                request.method.value,
                httpx2.URL(
                    scheme=SCHEME,
                    host=parsed.origin.host,
                    port=parsed.origin.port,
                    raw_path=parsed.target.encode("ascii"),
                ),
                # A value may hold the obs-text of RFC 9110, which only
                # Latin-1 carries byte for byte.
                headers=[
                    (name.encode("ascii"), value.encode("latin-1"))
                    for name, value in fields
                ],
                content=body,
                extensions={"timeout": _timeout(group.numbers.timeouts).as_dict()},
            )
        except _CAUGHT as raised:
            # Such as a URL longer than the library takes.
            error = typed_error(raised, origin=parsed.origin, shown=shown)
        else:
            return _Sent(
                origin=parsed.origin,
                shown=shown,
                url=parsed.text,
                request=library_request,
                gzip=gzip,
                grace=group.numbers.close_grace,
                tls_proxy=parsed.origin in self._tls_proxied,
            )
        raise error

    async def _start(self, sent: _Sent) -> httpx2.Response:
        try:
            with _marked():
                return await self._client.send(
                    sent.request, stream=True, follow_redirects=False
                )
        except _CAUGHT as raised:
            error = sent.error(raised)
        # Raised outside the handler, so that the library's exception is not
        # even the typed error's context.
        raise error


def _timeout(timeouts: Timeouts) -> httpx2.Timeout:
    return httpx2.Timeout(
        connect=timeouts.connect,
        read=timeouts.read,
        write=timeouts.write,
        pool=timeouts.pool,
    )


def _headers(response: httpx2.Response) -> Headers:
    return Headers(
        (name.decode("latin-1"), value.decode("latin-1"))
        for name, value in response.headers.raw
    )


def _accepted(response: httpx2.Response, sent: _Sent) -> ContentEncoding:
    # Refuses, before a byte of the body is handed on, a status that the port
    # cannot carry and an encoding that was not asked for. Encodings compare
    # without regard to case (RFC 9110 section 8.4.1), and a list of them is
    # never one that was asked for.
    if not _MIN_STATUS <= response.status_code <= _MAX_STATUS:
        raise _broken(sent.shown)
    values = response.headers.get_list("Content-Encoding")
    token = values[0].strip().lower() if len(values) == 1 else ""
    if not values or token == ContentEncoding.IDENTITY:
        return ContentEncoding.IDENTITY
    if token == ContentEncoding.GZIP and sent.gzip:
        return ContentEncoding.GZIP
    msg = (
        f'the response to "{sent.shown}" has a content encoding that was not asked for'
    )
    raise EncodingRefusedError(msg, url=sent.shown)


class _Body:
    """A response's body as served, read through the library's raw reader.

    The raw reader is the top of a chain of async generators, one for each
    layer of the library. Every one of them is closed here on every path
    out, and none is left to the garbage collector, which on trio reports
    one left open as a `ResourceWarning`.
    """

    def __init__(self, response: httpx2.Response, sent: _Sent) -> None:
        self._response = response
        self._sent = sent
        self._chunks = response.aiter_raw()
        # Whether the chain is held at a chunk it handed over, so that the
        # caller left the body between two reads.
        self._held = False

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> bytes:
        self._held = False
        try:
            with _marked():
                chunk = await anext(self._chunks)
        except _CAUGHT as raised:
            error = self._sent.error(raised)
        else:
            self._held = True
            return chunk
        raise error

    async def close(self, grace: float) -> None:
        # Shielded and bounded, so that a canceled caller still releases the
        # connection: in 2.16.2 a close that is canceled leaves it open, and
        # a later close does nothing. Whatever one step raises, the next still
        # runs, the connection is dropped, and the exchange's own outcome
        # stands.
        with anyio.move_on_after(grace, shield=True), _marked():
            if self._held:
                with contextlib.suppress(*_CAUGHT):
                    await self._unwind()
            with contextlib.suppress(*_CAUGHT):
                await self._chunks.aclose()
            with contextlib.suppress(*_CAUGHT):
                await self._response.aclose()

    async def _unwind(self) -> None:
        # Closing the raw reader alone ends only the generators that close
        # what they iterate: in both supported versions, the default
        # transport's response stream does not, so the `httpcore2` generator
        # under it would be left open. So the chain is resumed once under a
        # cancellation instead. Bytes that had already arrived are read and
        # dropped, the first wait raises the cancellation at the bottom of
        # the chain, and every generator ends on its way out, the one that
        # reads the connection closing it as it goes.
        with anyio.CancelScope() as unwinding:
            unwinding.cancel()
            async for _ in self._chunks:
                pass
