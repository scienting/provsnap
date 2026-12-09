# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Pure URL parsing, canonicalization, origin matching, and redaction.

Nothing else in provsnap parses an HTTPS URL to make a decision, and pydantic's
URL types are never used, because they normalize a host through IDNA. The
network edge (`provsnap._net.urls`), the engine, and the adapter contract suite
(`provsnap.testing`) share these rules so every layer accepts, canonicalizes,
and redacts URLs identically (ADR 0032, ADR 0065, ADR 0092).

A URL that provsnap may send meets every rule below; `parse_https_url` returns
a `ParsedUrl` in canonical form, or else a short reason string explaining the
first rule broken:

- No control character, white space, lone surrogate, or backslash appears
  anywhere in it.
- Its scheme is exactly `https`, and it has an authority.
- It holds no user-info.
- Its host is ASCII and not percent-encoded. It is lowercased in ASCII, and
  one trailing dot is removed. It must then be a hostname of letters, digits,
  and hyphens. It is never an IP address in any form that a URL parser reads
  as one: in brackets, or with a last label that is a number, as in
  `192.0.2.1`, `0xc0.0.2.1`, or `3221225985`.
- Its port is a number from 1 to 65535, and 443 when it names none.
- Every percent sign starts an escape of two hexadecimal digits.

In the path, an escape of an unreserved character is decoded, the dot segments
are removed as RFC 3986 section 5.2.4 removes them, and any character that
RFC 3986 does not allow there is percent-encoded as UTF-8; in the query, only
that encoding is done; the fragment is dropped. A path that names a directory,
as `/pub/.` and `/pub/%2E` do, then ends in `/`, where the rule for hosts that
serve named files only can see it (ADR 0061).

`redact` is the one redactor of provsnap: it drops user-info and the fragment,
and replaces each query value with `MARK` unless the host's policy names its
parameter safe (ADR 0065). Errors and events hold URLs only in that form;
`redact_target` gives the same form of a parsed URL's target, and `redact_url`
parses a string first so its host and path are kept when valid.
"""

import re
from collections.abc import Collection
from dataclasses import dataclass
from typing import NewType, override

from provsnap._core.canonical import ascii_lowercase
from provsnap._core.errors import InternalError

RedactedUrl = NewType("RedactedUrl", str)
"""A URL in the form that `redact` returns.

Only this form of a URL may appear in an error or an event: user-info and
the fragment are gone, and each query value is replaced by a fixed mark
unless its host's policy names it safe (ADR 0065).
"""

SCHEME = "https"
"""The only scheme that provsnap sends a request with."""

DEFAULT_PORT = 443
"""The port of an origin whose URL names none."""

MARK = "REDACTED"
"""What `redact` writes in place of each query value."""

MAX_PORT = 65535
"""The largest port number."""

MAX_HOST_LENGTH = 253
"""The longest hostname, in characters."""

_SCHEME_NAME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*", re.ASCII)
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)
# A URL parser reads a host whose last label is a number as an IPv4
# address, as the "ends in a number" check of the WHATWG URL standard does.
# Such a label is digits, or `0x` and hexadecimal digits, even none.
_NUMBER = re.compile(r"[0-9]+|0x[0-9a-f]*", re.ASCII)
_PORT = re.compile(r"[0-9]{1,5}", re.ASCII)
_ESCAPE = re.compile(r"%[0-9A-Fa-f]{2}", re.ASCII)
_STRAY_PERCENT = re.compile(r"%(?![0-9A-Fa-f]{2})", re.ASCII)
_AUTHORITY_END = re.compile(r"[/?]", re.ASCII)
# A scheme, if any, and the run of slashes and backslashes after it, which
# the WHATWG URL standard skips before an authority.
_REDACT_PREFIX = re.compile(r"(?:[A-Za-z][A-Za-z0-9+.-]*:)?[/\\]+", re.ASCII)

_UNRESERVED = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"
)
# The characters of RFC 3986 that a path may hold as they are, with `%` for
# the escapes, which the parser has checked.
_PATH_SAFE = _UNRESERVED | frozenset("!$&'()*+,;=:@/%")
_QUERY_SAFE = _PATH_SAFE | frozenset("?")
_PRINTABLE = frozenset(chr(code) for code in range(0x21, 0x7F))
_CONTROLS = frozenset(chr(code) for code in (*range(0x20), *range(0x7F, 0xA0)))
# Explicit Unicode whitespace code points outside `_CONTROLS` so the pure core
# never reads Python's version-dependent Unicode database (`str.isspace`).
_WHITESPACE = frozenset(
    chr(code)
    for code in (
        0x20,
        0xA0,
        0x1680,
        *range(0x2000, 0x200B),
        0x2028,
        0x2029,
        0x202F,
        0x205F,
        0x3000,
    )
)
_SURROGATES = range(0xD800, 0xE000)

_CONTROL = "it holds a control character or white space"
_SURROGATE = "it holds a lone surrogate, which is not Unicode text"
_BACKSLASH = "it holds a backslash"
_NOT_ABSOLUTE = "it is not an absolute URL with a host"
_WRONG_SCHEME = "its scheme is not https"
_USER_INFO = "it holds user-info"
_ADDRESS = "its host is an IP address"
_BAD_PORT = "its port is not a number from 1 to 65535"
_EMPTY_HOST = "its host is empty"
_NOT_ASCII = "its host is not ASCII"
_ENCODED_HOST = "its host is percent-encoded"
_NOT_A_NAME = "its host is not a hostname"
_BAD_ESCAPE = "it holds a percent sign that starts no escape"


def is_hostname(host: str) -> bool:
    """Say whether a string is a hostname in the canonical form of an origin.

    Args:
        host: The string.

    Returns:
        Whether it is lowercase labels of letters, digits, and hyphens,
        joined by dots, with no trailing dot, at most 253 characters long,
        and not an IP address in any form that a URL parser reads as one.
    """
    return (
        len(host) <= MAX_HOST_LENGTH
        and not _is_address(host)
        and all(_LABEL.fullmatch(label) for label in host.split("."))
    )


@dataclass(frozen=True, slots=True)
class UrlOrigin:
    """An origin that provsnap may reach: an `https` host with its port.

    Attributes:
        host: The hostname, in canonical form; see `is_hostname`.
        port: The port, from 1 to 65535.
    """

    host: str
    port: int = DEFAULT_PORT

    def __post_init__(self) -> None:
        """Check that the origin is in canonical form.

        Raises:
            InternalError: If the host is not a hostname in canonical form or
                the port is not a number from 1 to 65535.
        """
        if not (
            type(self.host) is str
            and is_hostname(self.host)
            and type(self.port) is int
            and 1 <= self.port <= MAX_PORT
        ):
            msg = (
                "an origin's host must be a lowercase hostname, and its port a"
                " number from 1 to 65535"
            )
            raise InternalError(msg)

    @property
    def authority(self) -> str:
        """The host, with `:` and the port unless the port is 443."""
        if self.port == DEFAULT_PORT:
            return self.host
        return f"{self.host}:{self.port}"

    @override
    def __str__(self) -> str:
        """Return the origin as the start of a URL, such as `https://host:8443`.

        Returns:
            The scheme, `://`, and the authority.
        """
        return f"{SCHEME}://{self.authority}"


def origin_from_text(text: str) -> UrlOrigin | None:
    """Return the origin that a string is the text of, as `str` writes it.

    Args:
        text: The string, such as `https://localhost:8443`.

    Returns:
        The origin whose text is exactly `text`, or `None` if there is none.
        There is none for another scheme, user-info, a path, or a host that
        is not a canonical hostname. Nor is there for a port that is out of
        range or written with leading zeros, or for port 443, which the text
        of an origin leaves out.
    """
    host, colon, port_text = text.removeprefix(f"{SCHEME}://").partition(":")
    port = port_number(port_text) if colon else DEFAULT_PORT
    if port is None or not is_hostname(host):
        return None
    origin = UrlOrigin(host, port)
    return origin if str(origin) == text else None


@dataclass(frozen=True, slots=True, repr=False)
class ParsedUrl:
    """A URL that the URL rules accept, in the canonical form that is sent.

    Only `parse_https_url` and its callers make one from a string; the
    constructor accepts only parts that are already canonical.

    Attributes:
        origin: Where the request goes.
        path: The path, which starts with `/`.
        query: The query without its `?`, or the empty string for none.
    """

    origin: UrlOrigin
    path: str
    query: str = ""

    def __post_init__(self) -> None:
        """Check that the parts are in canonical form.

        Raises:
            InternalError: If they are not, as when they were not made by the
                parser.
        """
        if not (
            type(self.origin) is UrlOrigin
            and type(self.path) is str
            and type(self.query) is str
            and well_escaped(self.path)
            and well_escaped(self.query)
            and self.path == _canonical_path(self.path)
            and self.query == _encode(self.query, _QUERY_SAFE)
        ):
            msg = "a ParsedUrl holds canonical parts; make it with parse_url"
            raise InternalError(msg)

    @property
    def target(self) -> str:
        """The path and the query, as a request line sends them."""
        if self.query:
            return f"{self.path}?{self.query}"
        return self.path

    @property
    def text(self) -> str:
        """The whole URL, unredacted, as it is sent."""
        return f"{self.origin}{self.target}"

    @property
    def is_directory(self) -> bool:
        """Whether the path ends in `/`, so that it names a directory."""
        return self.path.endswith("/")

    @override
    def __repr__(self) -> str:
        """Show the URL in redacted form only, so that no secret leaks.

        Returns:
            The class name and the redacted URL.
        """
        return f"ParsedUrl({redact_url(self)!r})"


def parse_https_url(text: str) -> ParsedUrl | str:
    """Parse an HTTPS URL into canonical parts, or return the reason it is refused.

    Args:
        text: The URL as given.

    Returns:
        A `ParsedUrl` in canonical form, or a short reason string naming the
        first rule that `text` breaks.
    """
    problem = character_problem(text) or _scheme_problem(text)
    if problem is not None:
        return problem
    rest = text.removeprefix(f"{SCHEME}://").partition("#")[0]
    authority = _AUTHORITY_END.split(rest)[0]
    if "@" in authority:
        return _USER_INFO
    origin = _origin(authority)
    if isinstance(origin, str):
        return origin
    path, _, query = rest[len(authority) :].partition("?")
    if not (well_escaped(path) and well_escaped(query)):
        return _BAD_ESCAPE
    return ParsedUrl(origin, _canonical_path(path), _encode(query, _QUERY_SAFE))


def resolve_reference(base: ParsedUrl, reference: str) -> str:
    """Resolve a redirect `Location` reference against a parsed base URL.

    The reference is resolved per RFC 3986 section 5.2.2, strictly, without
    removing dot segments, which `parse_https_url` removes on the result.

    Args:
        base: The parsed URL of the request that drew the redirect.
        reference: The `Location` header value, already checked for forbidden
            characters.

    Returns:
        The resolved target string, ready for `parse_https_url`.
    """
    # The fragment goes first, then the query, as appendix B splits a
    # reference, so that neither a `?` nor a `#` can end up in a scheme. A
    # scheme is what comes before the first `:` when no `/` does.
    rest, question, query_text = reference.partition("#")[0].partition("?")
    query = query_text if question else None
    head, colon, _ = rest.partition(":")
    if colon and head and "/" not in head:
        # The reference names its own scheme, so it is taken as it is.
        return _with_query(rest, query)
    if rest.startswith("//"):
        return _with_query(f"{SCHEME}:{rest}", query)
    current = f"{SCHEME}://{base.origin.authority}"
    if not rest:
        return _with_query(current + base.path, base.query if query is None else query)
    if not rest.startswith("/"):
        rest = base.path[: base.path.rfind("/") + 1] + rest
    return _with_query(current + rest, query)


def redact(url: str, safe: Collection[str] = frozenset()) -> RedactedUrl:
    """Return a URL in the form that provsnap writes anywhere.

    The URL need not be valid: any string is redacted, as is a relative
    reference such as `/path?query`. It is the form for a string that does
    not parse by the URL rules; a URL that parses, or one that provsnap has
    parsed, is shown with `redact_url`, which keeps its host and path.

    - User-info goes first. Everything up to the last `@` is dropped, since
      any of it could be user-info. A scheme and the run of slashes and
      backslashes after it stay, when the string starts with them and the
      run is not empty. That covers the forms that RFC 3986 reads, those
      that the WHATWG URL standard reads, such as `https:u:p@h/` and the
      same with backslashes after the colon, and a password that holds a raw
      `/`, `?`, or `#`, not percent-encoded, as a proxy setting's may. If
      what was dropped holds a `#`, what follows the `@` may be a fragment,
      so it goes too. If it holds a `?`, what follows may be the end of a
      query value and then more of the query: up to the first `&` it is
      replaced whole, and the rest is redacted as a query. A URL whose
      path, query, or fragment holds an `@` so loses what comes before it,
      its host included; `redact_url` shows a URL that parses with no such
      loss.
    - Then everything from the first `#` is dropped.
    - Each query parameter keeps its name and has its value replaced by
      `MARK`, unless its name is in `safe`. The query splits at `&` alone, as
      the WHATWG URL standard and Python's `parse_qs` split one, so a `;`
      belongs to a value, as does the text after it. A parameter with no `=`, or
      with an empty value, may be a bare key, so all of it is replaced.
    - Last, each character that is not printable ASCII, the space included,
      is percent-encoded as UTF-8, so the result is printable ASCII with no
      space.

    Args:
        url: The URL, as given, sent, or served.
        safe: The query parameters that the host's policy names safe to
            write unredacted. A name is compared as written, so an encoded
            form of a safe name is redacted.

    Returns:
        The redacted URL.

    Examples:
        >>> redact("https://user:secret@example.org/a?key=secret&page=2#top", {"page"})
        'https://example.org/a?key=REDACTED&page=2'
    """
    prefix = _REDACT_PREFIX.match(url)
    start = 0 if prefix is None else prefix.end()
    dropped, _, rest = url[start:].rpartition("@")
    if "#" in dropped:
        rest = ""
    elif "?" in dropped:
        # What follows the `@` may end a query value, so up to the next `&`
        # it is replaced whole, and the rest is read as a query. The fragment
        # goes first, so that none of it can pass for the query.
        _, separator, others = rest.partition("#")[0].partition("&")
        rest = f"?{MARK}{separator}{others}"
    head, question, query = rest.partition("#")[0].partition("?")
    shown = url[:start] + head + question + _redact_query(query, safe)
    return RedactedUrl(_printable(shown))


def redact_target(url: ParsedUrl, safe: Collection[str] = frozenset()) -> RedactedUrl:
    """Return the target of a parsed URL in redacted form.

    The query is redacted as `redact` redacts it. The path is kept as it is,
    even one that starts with `//` or holds an `@`, because a parsed URL
    holds no user-info. The result is what an event holds, and it matches the
    target that the server receives, but for the query's values.

    Args:
        url: The parsed URL.
        safe: The query parameters that the host's policy names safe to
            write unredacted.

    Returns:
        The path, and `?` and the redacted query if there is a query.
    """
    if not url.query:
        return RedactedUrl(url.path)
    return RedactedUrl(f"{url.path}?{_redact_query(url.query, safe)}")


def redact_url(
    url: ParsedUrl | str, safe: Collection[str] = frozenset()
) -> RedactedUrl:
    """Return a URL in redacted form, with its host and path kept.

    A parsed URL holds no user-info, so its origin and its path are shown as
    they are, and only its query is redacted, as `redact_target` does. A
    string is parsed by the URL rules first, whatever its origin, and shown
    the same way if it parses; one that does not parse is shown as `redact`
    shows it. Every writer of a URL uses this, the journal, the manifest,
    and the command line among them, so that an `@` in a path or a query,
    as SMILES and an `email=` parameter put there, costs no host.

    A string that parses shows its path as every URL parser reads it. So text
    that `redact` would drop as a possible password, such as the
    `/x:secret@h` of `https://user:8080/x:secret@h`, can appear here as a
    path. A value whose user-info may hold a raw `/`, as a proxy setting's
    may, is therefore passed to neither function: `parse_proxy` shows
    nothing of a proxy value.

    Args:
        url: The URL, parsed or as text.
        safe: The query parameters that the host's policy names safe to
            write unredacted.

    Returns:
        The redacted URL.

    Examples:
        >>> redact_url("https://example.org/smiles/C[C@H](N)O?email=me@example.org")
        'https://example.org/smiles/C%5BC@H%5D(N)O?email=REDACTED'
    """
    if isinstance(url, ParsedUrl):
        return RedactedUrl(f"{url.origin}{redact_target(url, safe)}")
    parsed = parse_https_url(url)
    if isinstance(parsed, ParsedUrl):
        return redact_url(parsed, safe)
    return redact(url, safe)


def character_problem(text: str) -> str | None:
    """Return the first forbidden character rule broken by `text`, or `None`.

    Args:
        text: The string to check.

    Returns:
        A reason string if `text` holds a control character, whitespace, lone
        surrogate, or backslash; otherwise `None`.
    """
    for char in text:
        if char in _CONTROLS or char in _WHITESPACE:
            return _CONTROL
        if ord(char) in _SURROGATES:
            return _SURROGATE
        if char == "\\":
            return _BACKSLASH
    return None


def no_controls(text: str) -> bool:
    """Return whether `text` holds no C0 or C1 control character.

    Args:
        text: The string to check.

    Returns:
        `True` when no character in `text` is a control character.
    """
    return _CONTROLS.isdisjoint(text)


def well_escaped(text: str) -> bool:
    """Return whether every `%` in `text` starts a two-hex-digit escape.

    Args:
        text: The string to check.

    Returns:
        `True` when no stray `%` appears in `text`.
    """
    return _STRAY_PERCENT.search(text) is None


def port_number(text: str) -> int | None:
    """Parse a port of 1 to 5 ASCII digits in `1..65535`, or return `None`.

    Args:
        text: The port text.

    Returns:
        The integer port, or `None` if invalid.
    """
    if _PORT.fullmatch(text) is None or not 1 <= int(text) <= MAX_PORT:
        return None
    return int(text)


def _scheme_problem(text: str) -> str | None:
    # Why a URL is not an `https` URL with an authority, or `None` if it is.
    scheme, colon, rest = text.partition(":")
    if not colon or _SCHEME_NAME.fullmatch(scheme) is None:
        return _NOT_ABSOLUTE
    if scheme != SCHEME:
        return _WRONG_SCHEME
    if not rest.startswith("//"):
        return _NOT_ABSOLUTE
    return None


def _origin(authority: str) -> UrlOrigin | str:  # noqa: PLR0911 - a return for each rule, in the order they are checked
    # Returns the origin of an authority without user-info, or the reason it
    # is refused.
    if authority.startswith("["):
        return _ADDRESS
    host, colon, port_text = authority.partition(":")
    port = DEFAULT_PORT
    if colon:
        number = port_number(port_text)
        if number is None:
            return _BAD_PORT
        port = number
    if not host:
        return _EMPTY_HOST
    if not host.isascii():
        return _NOT_ASCII
    if "%" in host:
        return _ENCODED_HOST
    name = ascii_lowercase(host).removesuffix(".")
    if _is_address(name):
        return _ADDRESS
    if not is_hostname(name):
        return _NOT_A_NAME
    return UrlOrigin(name, port)


def _is_address(host: str) -> bool:
    return _NUMBER.fullmatch(host.rpartition(".")[2]) is not None


def _canonical_path(path: str) -> str:
    decoded = _ESCAPE.sub(_decode_unreserved, path)
    return _encode(_remove_dot_segments(decoded), _PATH_SAFE)


def _decode_unreserved(escape: re.Match[str]) -> str:
    char = chr(int(escape.group()[1:], 16))
    if char in _UNRESERVED:
        return char
    return escape.group()


def _remove_dot_segments(path: str) -> str:
    # RFC 3986 section 5.2.4 for a path that starts with `/`, or is empty: a
    # `.` segment goes, a `..` segment takes the one before it with it, and a
    # path that ended in either still ends in `/`.
    segments = path.split("/")[1:]
    output: list[str] = []
    for index, segment in enumerate(segments, start=1):
        if segment == "..":
            output = output[:-1]
        if segment in {".", ".."}:
            if index == len(segments):
                output.append("")
        else:
            output.append(segment)
    return "/" + "/".join(output)


def _encode(text: str, safe: frozenset[str]) -> str:
    return "".join(char if char in safe else _percent(char) for char in text)


def _printable(text: str) -> str:
    return _encode(text, _PRINTABLE)


def _percent(char: str) -> str:
    # UTF-8, the encoding of `str.encode`. A lone surrogate is encoded as its
    # three bytes, so the redactor never fails; the parser refuses one before
    # it gets here.
    return "".join(f"%{byte:02X}" for byte in char.encode(errors="surrogatepass"))


def _redact_query(query: str, safe: Collection[str]) -> str:
    # A query splits at `&` alone, as the WHATWG URL standard and Python's
    # `parse_qs` split one, so a `;` is part of a value.
    return "&".join(_redact_part(part, safe) for part in query.split("&"))


def _redact_part(part: str, safe: Collection[str]) -> str:
    if not part:
        return part
    name, _, value = part.partition("=")
    if name in safe:
        return part
    if value:
        return f"{name}={MARK}"
    return MARK


def _with_query(text: str, query: str | None) -> str:
    if query is None:
        return text
    return f"{text}?{query}"
