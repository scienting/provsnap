# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The URL parsers of the network edge: origins, host matching, and proxies.

Pure HTTPS URL parsing, canonicalization, and redaction live in
`provsnap._core.urls`, so the network edge, the engine, and the adapter
contract suite enforce identical rules (ADR 0032, ADR 0065, ADR 0092). This
module exports those primitives, adds the network-layer error wrappers
(`parse_url` and `resolve_redirect`) that check allowed origins, and holds the
proxy URL parser (`parse_proxy`, ADR 0071).
"""

import ipaddress
import re
from collections.abc import Collection
from dataclasses import dataclass
from enum import StrEnum
from typing import override

from provsnap._core.errors import InternalError
from provsnap._core.urls import (
    DEFAULT_PORT,
    MARK,
    MAX_HOST_LENGTH,
    MAX_PORT,
    SCHEME,
    ParsedUrl,
    RedactedUrl,
    UrlOrigin,
    character_problem,
    is_hostname,
    no_controls,
    origin_from_text,
    parse_https_url,
    port_number,
    redact,
    redact_target,
    redact_url,
    resolve_reference,
    well_escaped,
)
from provsnap._net.errors import (
    RedirectRefusedError,
    SettingUnusableError,
    UrlNotAllowedError,
)

__all__ = [
    "DEFAULT_PORT",
    "MARK",
    "MAX_HOST_LENGTH",
    "MAX_PORT",
    "SCHEME",
    "ParsedUrl",
    "ProxyCredentials",
    "ProxyScheme",
    "ProxyUrl",
    "UrlOrigin",
    "is_hostname",
    "is_proxy_host",
    "origin_from_text",
    "parse_proxy",
    "parse_url",
    "redact",
    "redact_target",
    "redact_url",
    "resolve_redirect",
]

_BAD_PORT = "its port is not a number from 1 to 65535"
_NOT_ALLOWED = "its origin is not one that this client may reach"
_NOT_A_PROXY = "it does not start with http:// or https://"
_PROXY_TRAILER = "something follows its host and port: a path, a query, or a fragment"
_BAD_USER_INFO = "its user-info is not percent-encoded as RFC 3986 asks"
_NOT_UTF8 = "its user-info does not decode as UTF-8"
_NO_USER = "its user-info names no user"
_RAW_IN_USER_INFO = "its user-info holds a /, ?, or # that is not percent-encoded"
_BAD_USER = (
    "its user holds a colon or a control character, which Basic authentication"
    " cannot carry"
)
_CONTROL_AFTER_COLON = (
    "its password holds a control character, which Basic authentication cannot carry"
)
_NOT_IPV6 = "its host in brackets is not an IPv6 address"
_NOT_PROXY_HOST = "its host is neither a hostname nor an IP address"

_PROXY_AUTHORITY_END = re.compile(r"[/?#]")
# The characters that RFC 3986 allows in user-info, with `%` for the escapes.
_USER_INFO_TEXT = re.compile(r"[A-Za-z0-9._~!$&'()*+,;=:%-]*")
_BYTE_ESCAPE = re.compile(rb"%([0-9A-Fa-f]{2})")


def parse_url(url: str, allowed: Collection[UrlOrigin]) -> ParsedUrl:
    """Parse a URL that a caller asks for, and check it against the URL rules.

    Args:
        url: The URL.
        allowed: The origins that the caller is bound to.

    Returns:
        The URL's parts, in canonical form.

    Raises:
        UrlNotAllowedError: If the URL breaks a rule or names an origin
            outside `allowed`. The message names the rule and holds the URL
            in redacted form.
    """
    parsed = parse_https_url(url)
    if isinstance(parsed, ParsedUrl) and parsed.origin in allowed:
        return parsed
    shown = redact_url(parsed) if isinstance(parsed, ParsedUrl) else redact(url)
    reason = _NOT_ALLOWED if isinstance(parsed, ParsedUrl) else parsed
    msg = f'the URL "{shown}" is not allowed: {reason}'
    raise UrlNotAllowedError(msg, url=shown)


def resolve_redirect(
    current: ParsedUrl, location: str, allowed: Collection[UrlOrigin]
) -> ParsedUrl:
    """Resolve the `Location` of a redirect against the URL that drew it.

    The reference is resolved as RFC 3986 section 5.2.2 resolves it, strictly:
    a reference with a scheme keeps it, so `http:` and `HTTPS:` are both
    refused. An empty or fragment-only `Location` resolves to the current
    URL itself.

    Args:
        current: The URL of the request that drew the redirect.
        location: The `Location` header's value, as served.
        allowed: The origins that the client is bound to.

    Returns:
        The hop's URL, in canonical form.

    Raises:
        RedirectRefusedError: If the `Location` holds a character that the
            URL rules refuse, or the URL it resolves to breaks a rule or names
            an origin outside `allowed`. The message names the rule and holds
            the URL in redacted form.
    """
    problem = character_problem(location)
    if problem is not None:
        raise _refused_hop(redact(location), problem)
    target = resolve_reference(current, location)
    parsed = parse_https_url(target)
    if isinstance(parsed, ParsedUrl) and parsed.origin in allowed:
        return parsed
    if isinstance(parsed, ParsedUrl):
        raise _refused_hop(redact_url(parsed), _NOT_ALLOWED)
    raise _refused_hop(redact(target), parsed)


def _refused_hop(shown: RedactedUrl, reason: str) -> RedirectRefusedError:
    msg = f'the redirect to "{shown}" is refused: {reason}'
    return RedirectRefusedError(msg, url=shown)


class ProxyScheme(StrEnum):
    """The schemes that a proxy URL may name (ADR 0071)."""

    HTTP = "http"
    """A proxy reached in plain HTTP, on port 80 unless the URL names another."""

    HTTPS = "https"
    """A proxy reached over TLS, on port 443 unless the URL names another."""


_PROXY_SCHEMES = {scheme.value: scheme for scheme in ProxyScheme}
_PROXY_PORTS = {ProxyScheme.HTTP: 80, ProxyScheme.HTTPS: 443}


@dataclass(frozen=True, slots=True, repr=False)
class ProxyCredentials:
    """The user and the password that a proxy URL holds, decoded.

    The transport hands them to the HTTP library apart from the proxy's URL
    (ADR 0071). Its `repr` and `str` show neither.

    Attributes:
        username: The user, which is not empty.
        password: The password, or `None` when the URL names none.
    """

    username: str
    password: str | None = None

    def __post_init__(self) -> None:
        """Check that the Basic authentication of RFC 7617 can carry the values.

        Raises:
            InternalError: If the user is empty, holds a colon, or either value
                holds a control character. The message shows neither value.
        """
        if not (
            type(self.username) is str
            and self.username
            and ":" not in self.username
            and no_controls(self.username)
            and (
                self.password is None
                or (type(self.password) is str and no_controls(self.password))
            )
        ):
            msg = (
                "a proxy's user is text that is not empty and holds no colon, and"
                " neither it nor a password holds a control character"
            )
            raise InternalError(msg)

    @override
    def __repr__(self) -> str:
        """Show that credentials are present, and nothing of them.

        Returns:
            The class name and a word that stands for the hidden values.
        """
        return "ProxyCredentials(hidden)"


@dataclass(frozen=True, slots=True)
class ProxyUrl:
    """A proxy URL that the rules for proxies accept, in parts.

    Only `parse_proxy` makes one. The transport builds the proxy's URL for the
    HTTP library from the scheme, the host, and the port, and hands it the
    credentials apart (ADR 0071).

    Attributes:
        scheme: `http` or `https`.
        host: A lowercase hostname, an IPv4 address in dotted-decimal form, or
            a lowercase IPv6 address without its brackets.
        port: The port, from 1 to 65535.
        credentials: The decoded user-info, or `None` when the URL holds none.
    """

    scheme: ProxyScheme
    host: str
    port: int
    credentials: ProxyCredentials | None = None

    def __post_init__(self) -> None:
        """Check that the parts are those that `parse_proxy` gives.

        Raises:
            InternalError: If they are not, as when they were not made by the
                parser.
        """
        if not (
            type(self.scheme) is ProxyScheme
            and type(self.host) is str
            and is_proxy_host(self.host)
            and type(self.port) is int
            and 1 <= self.port <= MAX_PORT
            and (self.credentials is None or type(self.credentials) is ProxyCredentials)
        ):
            msg = (
                "a ProxyUrl holds a scheme, a host alone, a port from 1 to 65535,"
                " and credentials; make it with parse_proxy"
            )
            raise InternalError(msg)


def parse_proxy(value: str, *, source: str) -> ProxyUrl:
    """Parse a proxy URL, such as the value of `HTTPS_PROXY`, by the proxy rules.

    These rules are stricter than a URL's in some ways, and allow what an
    origin never may in others: a scheme of `http`, user-info, and an IP
    address. Every rule below must hold.

    - No control character, white space, lone surrogate, or backslash
      appears in the value.
    - It starts with `http://` or `https://`, in lowercase. A value with no
      scheme is refused, never read as `http://`, so provsnap never guesses
      whether a proxy speaks TLS.
    - Nothing follows the host and port but an optional `/`.
    - User-info, if any, holds only the characters that RFC 3986 allows
      there, with well-formed escapes. It decodes as UTF-8 into a user, which
      is not empty, and, after the first `:`, a password. As the Basic
      authentication of RFC 7617 requires, the user holds no `:`, and neither
      holds a control character.
    - The host is a hostname, lowercased with one trailing dot removed; an
      IPv4 address in dotted-decimal form; or an IPv6 address in brackets,
      with no zone.
    - The port is a number from 1 to 65535, or else 80 for `http` and 443
      for `https`.

    Args:
        value: The proxy URL.
        source: Where the value came from, such as `HTTPS_PROXY`, for the
            message.

    Returns:
        The proxy's parts.

    Raises:
        SettingUnusableError: If the value breaks a rule. The message names
            the source and the rule, and holds no part of the value. So no
            user-info can leak through it, in any part or in any encoding.
    """
    result = _parse_proxy(value)
    if isinstance(result, str):
        msg = f"the proxy URL in {source} cannot be used: {result}"
        raise SettingUnusableError(msg)
    return result


def _parse_proxy(value: str) -> ProxyUrl | str:
    # Returns the parts, or the reason the value is refused.
    problem = character_problem(value)
    if problem is not None:
        return problem
    scheme_text, separator, rest = value.partition("://")
    scheme = _PROXY_SCHEMES.get(scheme_text)
    if not separator or scheme is None:
        return _NOT_A_PROXY
    authority = _PROXY_AUTHORITY_END.split(rest)[0]
    trailer = rest[len(authority) :]
    if trailer not in {"", "/"}:
        # An `@` after a raw separator ends user-info that holds one.
        return _RAW_IN_USER_INFO if "@" in trailer else _PROXY_TRAILER
    user_info, at, host_port = authority.rpartition("@")
    credentials = _proxy_credentials(user_info) if at else None
    if isinstance(credentials, str):
        return credentials
    address = _proxy_address(host_port, _PROXY_PORTS[scheme])
    if isinstance(address, str):
        return address
    host, port = address
    return ProxyUrl(scheme, host, port, credentials)


def _proxy_credentials(user_info: str) -> ProxyCredentials | str:
    # The decoded user and password, or the reason the user-info is refused.
    if _USER_INFO_TEXT.fullmatch(user_info) is None or not well_escaped(user_info):
        return _BAD_USER_INFO
    user_text, colon, password_text = user_info.partition(":")
    username = _decoded(user_text)
    password = _decoded(password_text)
    if username is None or password is None:
        return _NOT_UTF8
    if not username:
        return _NO_USER
    if ":" in username or not no_controls(username):
        return _BAD_USER
    if not no_controls(password):
        return _CONTROL_AFTER_COLON
    return ProxyCredentials(username, password if colon else None)


def _decoded(text: str) -> str | None:
    # Percent-decodes ASCII text as UTF-8, or gives `None` if the bytes are
    # not UTF-8.
    raw = _BYTE_ESCAPE.sub(_escaped_byte, text.encode())
    try:
        decoded = raw.decode()
    except UnicodeDecodeError:
        return None
    return decoded


def _escaped_byte(escape: re.Match[bytes]) -> bytes:
    return bytes([int(escape.group(1), 16)])


def _proxy_address(host_port: str, default_port: int) -> tuple[str, int] | str:
    # The host and port of a proxy, or the reason they are refused.
    if host_port.startswith("["):
        address, closed, port_part = host_port[1:].partition("]")
        if not closed or not _is_ipv6(address):
            return _NOT_IPV6
        host = address.lower()
    else:
        name, colon, port_text = host_port.partition(":")
        port_part = colon + port_text
        named = _proxy_host(name)
        if named is None:
            return _NOT_PROXY_HOST
        host = named
    port = _proxy_port(port_part, default_port)
    if port is None:
        return _BAD_PORT
    return host, port


def is_proxy_host(text: str) -> bool:
    """Say whether a string is a proxy's host as `ProxyUrl.host` holds one.

    Args:
        text: The string.

    Returns:
        Whether it is a hostname in canonical form, an IPv4 address in
        dotted-decimal form, or a lowercase IPv6 address without brackets or
        zone: a host alone, with no user-info and no port.
    """
    return (
        is_hostname(text) or _is_ipv4(text) or (text == text.lower() and _is_ipv6(text))
    )


def _proxy_host(text: str) -> str | None:
    # A proxy's host that is not in brackets, in canonical form, or `None`.
    if not text.isascii():
        return None
    lowered = text.lower()
    if _is_ipv4(lowered):
        return lowered
    name = lowered.removesuffix(".")
    return name if is_hostname(name) else None


def _proxy_port(part: str, default_port: int) -> int | None:
    # The port from the text after the host, which is empty or starts with
    # `:`, or `None`.
    if not part:
        return default_port
    if not part.startswith(":"):
        return None
    return port_number(part[1:])


def _is_ipv4(text: str) -> bool:
    # Dotted decimal only: the standard library refuses fewer than four
    # parts, leading zeros, and any other base.
    try:
        ipaddress.IPv4Address(text)
    except ValueError:
        return False
    return True


def _is_ipv6(text: str) -> bool:
    # An address with a zone, such as `fe80::1%25eth0`, is refused.
    if "%" in text:
        return False
    try:
        ipaddress.IPv6Address(text)
    except ValueError:
        return False
    return True
