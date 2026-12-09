# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Tests for the one URL parser and the one redactor, `provsnap._net.urls`.

These tests open no socket, file, or server, so that the mutation run can
select them (ADR 0067). The table of hostile URLs holds each form that the
URL rules refuse, each with its exact error; the tables of the examples in
RFC 3986 pin how the `Location` of a redirect is resolved.
"""

import base64
import string
import urllib.parse

import httpx2
import pytest
from exact_errors import raises_exactly, untyped
from hypothesis import given
from hypothesis import strategies as st

from provsnap._core.errors import InternalError
from provsnap._net.errors import (
    RedirectRefusedError,
    SettingUnusableError,
    UrlNotAllowedError,
)
from provsnap._net.urls import (
    DEFAULT_PORT,
    MARK,
    MAX_HOST_LENGTH,
    MAX_PORT,
    SCHEME,
    ParsedUrl,
    ProxyCredentials,
    ProxyScheme,
    ProxyUrl,
    UrlOrigin,
    is_hostname,
    is_proxy_host,
    origin_from_text,
    parse_proxy,
    parse_url,
    redact,
    redact_target,
    redact_url,
    resolve_redirect,
)

DATA = UrlOrigin("data.rcsb.org")
SEARCH = UrlOrigin("search.rcsb.org")
LOCAL = UrlOrigin("localhost", 8443)
LOWEST = UrlOrigin("localhost", 1)
HIGHEST = UrlOrigin("localhost", 65535)
ALLOWED = frozenset({DATA, SEARCH, LOCAL, LOWEST, HIGHEST})
"""The origins that the tests' client is bound to."""

CONTROL = "it holds a control character or white space"
SURROGATE = "it holds a lone surrogate, which is not Unicode text"
BACKSLASH = "it holds a backslash"
NOT_ABSOLUTE = "it is not an absolute URL with a host"
WRONG_SCHEME = "its scheme is not https"
USER_INFO = "it holds user-info"
ADDRESS = "its host is an IP address"
BAD_PORT = "its port is not a number from 1 to 65535"
EMPTY_HOST = "its host is empty"
NOT_ASCII = "its host is not ASCII"
ENCODED_HOST = "its host is percent-encoded"
NOT_A_NAME = "its host is not a hostname"
BAD_ESCAPE = "it holds a percent sign that starts no escape"
NOT_ALLOWED = "its origin is not one that this client may reach"

LONG_LABEL = "a" * 64
LONGEST_NAME = ".".join(["a" * 63] * 3 + ["a" * 61])
"""A hostname of exactly 253 characters, the longest allowed."""

TOO_LONG_NAME = ".".join(["a" * 63] * 3 + ["a" * 62])
"""A name of 254 characters, each of whose labels is short enough."""

HOSTILE = [
    # User-info, which could make a reader take the declared host for a user.
    ("https://data.rcsb.org@evil.example/", "https://evil.example/", USER_INFO),
    ("https://user:secret@data.rcsb.org/", "https://data.rcsb.org/", USER_INFO),
    ("https://@data.rcsb.org/", "https://data.rcsb.org/", USER_INFO),
    # A declared host as a prefix, a suffix, or a part of another.
    (
        "https://data.rcsb.org.evil.example/",
        "https://data.rcsb.org.evil.example/",
        NOT_ALLOWED,
    ),
    ("https://rcsb.org/", "https://rcsb.org/", NOT_ALLOWED),
    ("https://xdata.rcsb.org/", "https://xdata.rcsb.org/", NOT_ALLOWED),
    ("https://evil.example/", "https://evil.example/", NOT_ALLOWED),
    # The ASCII form, under IDNA, of a look-alike of `data` with a Cyrillic `\u0430`.
    ("https://xn--dta-6cd.rcsb.org/", "https://xn--dta-6cd.rcsb.org/", NOT_ALLOWED),
    # A declared host on another port, and an allowed port on another host.
    ("https://data.rcsb.org:8443/", "https://data.rcsb.org:8443/", NOT_ALLOWED),
    ("https://localhost/", "https://localhost/", NOT_ALLOWED),
    ("https://localhost:8444/", "https://localhost:8444/", NOT_ALLOWED),
    # IP literals in every form that a URL parser reads as an address.
    ("https://192.0.2.1/", "https://192.0.2.1/", ADDRESS),
    ("https://192.0.2.1./", "https://192.0.2.1./", ADDRESS),
    ("https://[::1]/", "https://[::1]/", ADDRESS),
    ("https://[::ffff:192.0.2.1]:443/", "https://[::ffff:192.0.2.1]:443/", ADDRESS),
    ("https://[2001:db8::1]:8443/", "https://[2001:db8::1]:8443/", ADDRESS),
    ("https://3221225985/", "https://3221225985/", ADDRESS),
    ("https://0xc0000201/", "https://0xc0000201/", ADDRESS),
    ("https://0XC0.0.2.1/", "https://0XC0.0.2.1/", ADDRESS),
    ("https://0300.0.2.1/", "https://0300.0.2.1/", ADDRESS),
    ("https://192.0x00.2.1/", "https://192.0x00.2.1/", ADDRESS),
    ("https://data.rcsb.0x/", "https://data.rcsb.0x/", ADDRESS),
    ("https://data.rcsb.9/", "https://data.rcsb.9/", ADDRESS),
    ("https://0/", "https://0/", ADDRESS),
    # Two trailing dots, empty labels, and labels of other characters than
    # letters, digits, and inner hyphens.
    ("https://data.rcsb.org../", "https://data.rcsb.org../", NOT_A_NAME),
    ("https://data..rcsb.org/", "https://data..rcsb.org/", NOT_A_NAME),
    ("https://.data.rcsb.org/", "https://.data.rcsb.org/", NOT_A_NAME),
    ("https://./", "https://./", NOT_A_NAME),
    ("https://-data.rcsb.org/", "https://-data.rcsb.org/", NOT_A_NAME),
    ("https://data-.rcsb.org/", "https://data-.rcsb.org/", NOT_A_NAME),
    ("https://data_x.rcsb.org/", "https://data_x.rcsb.org/", NOT_A_NAME),
    ("https://*.rcsb.org/", "https://*.rcsb.org/", NOT_A_NAME),
    (f"https://{LONG_LABEL}.org/", f"https://{LONG_LABEL}.org/", NOT_A_NAME),
    (f"https://{TOO_LONG_NAME}/", f"https://{TOO_LONG_NAME}/", NOT_A_NAME),
    # A host that is not ASCII: a look-alike with a Cyrillic `\u0430`.
    ("https://d\u0430ta.rcsb.org/", "https://d%D0%B0ta.rcsb.org/", NOT_ASCII),
    ("https://data.rcsb.\uff4frg/", "https://data.rcsb.%EF%BD%8Frg/", NOT_ASCII),
    # A percent-encoded host, an encoded dot among them.
    ("https://data%2Ercsb.org/", "https://data%2Ercsb.org/", ENCODED_HOST),
    ("https://data.rcsb%2eorg/", "https://data.rcsb%2eorg/", ENCODED_HOST),
    ("https://%64ata.rcsb.org/", "https://%64ata.rcsb.org/", ENCODED_HOST),
    # An empty host.
    ("https:///x", "https:///x", EMPTY_HOST),
    ("https://:443/", "https://:443/", EMPTY_HOST),
    ("https://?q=1", "https://?q=REDACTED", EMPTY_HOST),
    # A port that is not a number from 1 to 65535.
    ("https://data.rcsb.org:/", "https://data.rcsb.org:/", BAD_PORT),
    ("https://data.rcsb.org:0/", "https://data.rcsb.org:0/", BAD_PORT),
    ("https://data.rcsb.org:65536/", "https://data.rcsb.org:65536/", BAD_PORT),
    ("https://data.rcsb.org:123456/", "https://data.rcsb.org:123456/", BAD_PORT),
    ("https://data.rcsb.org:44x/", "https://data.rcsb.org:44x/", BAD_PORT),
    ("https://data.rcsb.org:+443/", "https://data.rcsb.org:+443/", BAD_PORT),
    ("https://data.rcsb.org:1:2/", "https://data.rcsb.org:1:2/", BAD_PORT),
    ("https://data.rcsb.org:\uff18/", "https://data.rcsb.org:%EF%BC%98/", BAD_PORT),
    # A backslash, which the WHATWG URL standard reads as a slash.
    ("https://data.rcsb.org\\@evil.example/", "https://evil.example/", BACKSLASH),
    ("https://data.rcsb.org\\evil", "https://data.rcsb.org\\evil", BACKSLASH),
    ("https://data.rcsb.org/a\\b", "https://data.rcsb.org/a\\b", BACKSLASH),
    # Control characters and white space, anywhere, the fragment included.
    ("https://data.rcsb.org/a b", "https://data.rcsb.org/a%20b", CONTROL),
    (" https://data.rcsb.org/", "%20https://data.rcsb.org/", CONTROL),
    ("https://data.rcsb.org/\t", "https://data.rcsb.org/%09", CONTROL),
    ("https://data.rcsb.org/a\r\nX: y", "https://data.rcsb.org/a%0D%0AX:%20y", CONTROL),
    ("https://data.rcsb.org/\x00", "https://data.rcsb.org/%00", CONTROL),
    ("https://data.rcsb.org/\x1f", "https://data.rcsb.org/%1F", CONTROL),
    ("https://data.rcsb.org/\x7f", "https://data.rcsb.org/%7F", CONTROL),
    ("https://data.rcsb.org/\x80", "https://data.rcsb.org/%C2%80", CONTROL),
    ("https://data.rcsb.org/\x85", "https://data.rcsb.org/%C2%85", CONTROL),
    ("https://data.rcsb.org/\x9f", "https://data.rcsb.org/%C2%9F", CONTROL),
    ("https://data.rcsb.org/\u3000", "https://data.rcsb.org/%E3%80%80", CONTROL),
    ("https://data.rcsb.org/#a b", "https://data.rcsb.org/", CONTROL),
    ("https://data.rcsb.org/a b\\c", "https://data.rcsb.org/a%20b\\c", CONTROL),
    ("https://data.rcsb.org/a\\b c", "https://data.rcsb.org/a\\b%20c", BACKSLASH),
    # A lone surrogate, which is not Unicode text.
    ("https://data.rcsb.org/\ud800", "https://data.rcsb.org/%ED%A0%80", SURROGATE),
    ("https://data.rcsb.org/\udfff", "https://data.rcsb.org/%ED%BF%BF", SURROGATE),
    # Another scheme, or none.
    ("http://data.rcsb.org/", "http://data.rcsb.org/", WRONG_SCHEME),
    ("HTTPS://data.rcsb.org/", "HTTPS://data.rcsb.org/", WRONG_SCHEME),
    ("ftp://data.rcsb.org/", "ftp://data.rcsb.org/", WRONG_SCHEME),
    ("data.rcsb.org:443/", "data.rcsb.org:443/", WRONG_SCHEME),
    ("https:data.rcsb.org/", "https:data.rcsb.org/", NOT_ABSOLUTE),
    ("https:/data.rcsb.org/", "https:/data.rcsb.org/", NOT_ABSOLUTE),
    ("//data.rcsb.org/", "//data.rcsb.org/", NOT_ABSOLUTE),
    ("data.rcsb.org/x", "data.rcsb.org/x", NOT_ABSOLUTE),
    ("/x", "/x", NOT_ABSOLUTE),
    ("", "", NOT_ABSOLUTE),
    ("1https://data.rcsb.org/", "1https://data.rcsb.org/", NOT_ABSOLUTE),
    (":https://data.rcsb.org/", ":https://data.rcsb.org/", NOT_ABSOLUTE),
    # A percent sign that starts no escape.
    ("https://data.rcsb.org/a%", "https://data.rcsb.org/a%", BAD_ESCAPE),
    ("https://data.rcsb.org/a%2", "https://data.rcsb.org/a%2", BAD_ESCAPE),
    ("https://data.rcsb.org/a%zz", "https://data.rcsb.org/a%zz", BAD_ESCAPE),
    ("https://data.rcsb.org/?q=%", "https://data.rcsb.org/?q=REDACTED", BAD_ESCAPE),
    ("https://data.rcsb.org/a%2?0b", "https://data.rcsb.org/a%2?REDACTED", BAD_ESCAPE),
]
"""Each hostile URL, its redacted form, and the rule it breaks."""

ACCEPTED = [
    # The declared host, in any case, with one trailing dot, and port 443.
    (
        "https://data.rcsb.org/rest/v1/core/entry/4HHB",
        DATA,
        "/rest/v1/core/entry/4HHB",
        "",
    ),
    ("https://DATA.Rcsb.ORG/x", DATA, "/x", ""),
    ("https://data.rcsb.org./x", DATA, "/x", ""),
    ("https://data.rcsb.org:443/x", DATA, "/x", ""),
    ("https://data.rcsb.org:00443/x", DATA, "/x", ""),
    ("https://localhost:8443/x", LOCAL, "/x", ""),
    ("https://LocalHost.:08443/x", LOCAL, "/x", ""),
    ("https://localhost:1/x", LOWEST, "/x", ""),
    ("https://localhost:65535/x", HIGHEST, "/x", ""),
    # An empty path, a query, and a fragment, which is dropped.
    ("https://data.rcsb.org", DATA, "/", ""),
    ("https://data.rcsb.org?q=1", DATA, "/", "q=1"),
    ("https://data.rcsb.org#top", DATA, "/", ""),
    ("https://data.rcsb.org/x#frag", DATA, "/x", ""),
    ("https://data.rcsb.org/x?#frag", DATA, "/x", ""),
    ("https://data.rcsb.org/x?q=1#f?g", DATA, "/x", "q=1"),
    ("https://data.rcsb.org/x?a=1?b=2", DATA, "/x", "a=1?b=2"),
    # Dot segments, removed as RFC 3986 removes them.
    ("https://data.rcsb.org/a/./b/../c", DATA, "/a/c", ""),
    ("https://data.rcsb.org/a/b/..", DATA, "/a/", ""),
    ("https://data.rcsb.org/a/b/.", DATA, "/a/b/", ""),
    ("https://data.rcsb.org/a/b/../", DATA, "/a/", ""),
    ("https://data.rcsb.org/..", DATA, "/", ""),
    ("https://data.rcsb.org/.", DATA, "/", ""),
    ("https://data.rcsb.org/../../x", DATA, "/x", ""),
    ("https://data.rcsb.org/a//../b", DATA, "/a/b", ""),
    ("https://data.rcsb.org/a/b//..", DATA, "/a/b/", ""),
    ("https://data.rcsb.org/a/.b/..c/c./d..", DATA, "/a/.b/..c/c./d..", ""),
    ("https://data.rcsb.org//a", DATA, "//a", ""),
    # Escapes of unreserved characters are decoded, so encoded dots are dots.
    ("https://data.rcsb.org/pub/%2E", DATA, "/pub/", ""),
    ("https://data.rcsb.org/a/%2e%2E/b", DATA, "/b", ""),
    ("https://data.rcsb.org/%41%7e%2D%5F%30", DATA, "/A~-_0", ""),
    ("https://data.rcsb.org/%2F%2f%20%25", DATA, "/%2F%2f%20%25", ""),
    # Characters that RFC 3986 does not allow are encoded as UTF-8.
    ("https://data.rcsb.org/\u00e9", DATA, "/%C3%A9", ""),
    ("https://data.rcsb.org/a{b}", DATA, "/a%7Bb%7D", ""),
    ('https://data.rcsb.org/"<>^`|[]', DATA, "/%22%3C%3E%5E%60%7C%5B%5D", ""),
    ("https://data.rcsb.org/!$&'()*+,;=:@~", DATA, "/!$&'()*+,;=:@~", ""),
    ("https://data.rcsb.org/?a=1&b=\u00e9", DATA, "/", "a=1&b=%C3%A9"),
    ("https://data.rcsb.org/?a=/?:@!$'()*+,;", DATA, "/", "a=/?:@!$'()*+,;"),
    ("https://data.rcsb.org/?a=[x]{y}", DATA, "/", "a=%5Bx%5D%7By%7D"),
    ("https://data.rcsb.org/?a=%2F%2e", DATA, "/", "a=%2F%2e"),
]
"""Each accepted URL, with its origin, canonical path, and canonical query."""


@pytest.mark.parametrize(("url", "shown", "reason"), HOSTILE)
def test_a_hostile_url_is_refused(url: str, shown: str, reason: str) -> None:
    """Each form is refused with the rule it breaks, and shown only redacted."""
    with raises_exactly(
        UrlNotAllowedError, f'the URL "{shown}" is not allowed: {reason}'
    ):
        parse_url(url, ALLOWED)


def test_a_refusal_carries_the_redacted_url_and_no_attempt() -> None:
    """The error's URL is the redacted one, and no attempt was used."""
    with pytest.raises(UrlNotAllowedError) as caught:
        parse_url("https://user:secret@evil.example/a?token=secret#x", ALLOWED)
    assert caught.value.url == "https://evil.example/a?token=REDACTED"
    assert caught.value.attempts_used == 0
    assert "secret" not in str(caught.value)


def test_no_origin_is_allowed_by_default() -> None:
    """A client bound to no origin reaches none."""
    with raises_exactly(
        UrlNotAllowedError,
        f'the URL "https://data.rcsb.org/" is not allowed: {NOT_ALLOWED}',
    ):
        parse_url("https://data.rcsb.org/", frozenset())


@pytest.mark.parametrize(("url", "origin", "path", "query"), ACCEPTED)
def test_an_accepted_url_comes_back_canonical(
    url: str, origin: UrlOrigin, path: str, query: str
) -> None:
    """The parts are lowercased, normalized, and encoded as they are sent."""
    parsed = parse_url(url, ALLOWED)
    assert (parsed.origin, parsed.path, parsed.query) == (origin, path, query)
    assert parse_url(parsed.text, ALLOWED) == parsed


def test_the_parts_rebuild_the_url_that_is_sent() -> None:
    """The text is the origin, the path, and the query, with port 443 left out."""
    parsed = parse_url("https://Data.rcsb.org.:443/a/../b?x=1#f", ALLOWED)
    assert parsed.target == "/b?x=1"
    assert parsed.text == "https://data.rcsb.org/b?x=1"
    plain = parse_url("https://localhost:8443/c", ALLOWED)
    assert plain.target == "/c"
    assert plain.text == "https://localhost:8443/c"


@pytest.mark.parametrize(
    ("url", "directory"),
    [
        ("https://data.rcsb.org", True),
        ("https://data.rcsb.org/pub/", True),
        ("https://data.rcsb.org/pub/.", True),
        ("https://data.rcsb.org/pub/%2E", True),
        ("https://data.rcsb.org/pub/x/..", True),
        ("https://data.rcsb.org/pub/?C=M;O=D", True),
        ("https://data.rcsb.org/pub/file.gz", False),
        ("https://data.rcsb.org/pub/file.gz?x=/", False),
        ("https://data.rcsb.org/pub/%2F", False),
    ],
)
def test_a_path_that_ends_in_a_slash_names_a_directory(
    url: str, *, directory: bool
) -> None:
    """The check sees the path after dot segments and encoded dots are resolved."""
    assert parse_url(url, ALLOWED).is_directory is directory


def test_a_parsed_url_shows_only_its_redacted_form() -> None:
    """Its `repr` holds no query value, so it is safe in a traceback."""
    parsed = parse_url("https://data.rcsb.org/a?token=secret", ALLOWED)
    assert repr(parsed) == "ParsedUrl('https://data.rcsb.org/a?token=REDACTED')"


@pytest.mark.parametrize(
    ("origin", "path", "query"),
    [
        (DATA, "a", ""),
        (DATA, "", ""),
        (DATA, "/a/../b", ""),
        (DATA, "/a/.", ""),
        (DATA, "/%41", ""),
        (DATA, "/a b", ""),
        (DATA, "/\u00e9", ""),
        (DATA, "/a%", ""),
        (DATA, "/", "a b"),
        (DATA, "/", "a#b"),
        (DATA, "/", "a%"),
        (DATA, "/", "\ud800"),
        (untyped("https://data.rcsb.org"), "/", ""),
        (DATA, untyped(b"/"), ""),
        (DATA, "/", untyped(None)),
    ],
)
def test_a_parsed_url_holds_only_canonical_parts(
    origin: UrlOrigin, path: str, query: str
) -> None:
    """Parts that the parser would not give are misuse."""
    with raises_exactly(
        InternalError, "a ParsedUrl holds canonical parts; make it with parse_url"
    ):
        ParsedUrl(origin, path, query)


def test_canonical_parts_make_a_parsed_url() -> None:
    """The parser's own output can be made directly, with no query by default."""
    assert ParsedUrl(DATA, "/a%2F%C3%A9", "b=%5B") == parse_url(
        "https://data.rcsb.org/a%2F\u00e9?b=[", ALLOWED
    )
    assert ParsedUrl(DATA, "/").query == ""


@pytest.mark.parametrize(
    "host",
    [
        "a",
        "localhost",
        "data.rcsb.org",
        "a-b.c-d",
        "a1.b2",
        "1a.example",
        "123.example",
        "a.1a",
        "a.0x1g",
        "xn--dta-6cd.rcsb.org",
        "a" * 63,
        LONGEST_NAME,
    ],
)
def test_a_hostname(host: str) -> None:
    """Lowercase labels of letters, digits, and inner hyphens, up to 253 long."""
    assert is_hostname(host)


@pytest.mark.parametrize(
    "host",
    [
        "",
        "A",
        "Data.rcsb.org",
        "a.",
        ".a",
        "a..b",
        "-a",
        "a-",
        "a_b",
        "a b",
        "a" * 64,
        TOO_LONG_NAME,
        "\u00e9",
        "1.2.3.4",
        "1",
        "a.1",
        "a.0x",
        "a.0xff",
        "[::1]",
        "a:1",
    ],
)
def test_not_a_hostname(host: str) -> None:
    """Anything else, an address in any form that a parser reads as one included."""
    assert not is_hostname(host)


def test_the_longest_hostname() -> None:
    """The limits that the tables rest on."""
    assert len(LONGEST_NAME) == MAX_HOST_LENGTH == 253
    assert len(TOO_LONG_NAME) == 254
    assert (SCHEME, DEFAULT_PORT, MAX_PORT, MARK) == ("https", 443, 65535, "REDACTED")


@pytest.mark.parametrize(
    ("host", "port", "text", "authority"),
    [
        ("data.rcsb.org", 443, "https://data.rcsb.org", "data.rcsb.org"),
        ("localhost", 8443, "https://localhost:8443", "localhost:8443"),
        ("a", 1, "https://a:1", "a:1"),
        ("a", 65535, "https://a:65535", "a:65535"),
    ],
)
def test_an_origin_is_a_host_with_its_port(
    host: str, port: int, text: str, authority: str
) -> None:
    """Port 443 is left out of its text, as of its authority.

    Each origin is made inside the test, not when the tests are collected, so
    that the mutation run tests the constructor that it changed.
    """
    origin = UrlOrigin(host, port)
    assert (origin.host, origin.port) == (host, port)
    assert str(origin) == text
    assert origin.authority == authority
    assert UrlOrigin(host) == UrlOrigin(host, DEFAULT_PORT)


@pytest.mark.parametrize(
    ("host", "port"),
    [
        ("Data.rcsb.org", 443),
        ("data.rcsb.org.", 443),
        ("192.0.2.1", 443),
        ("", 443),
        ("user:secret@data.rcsb.org", 443),
        ("data.rcsb.org", 0),
        ("data.rcsb.org", 65536),
        ("data.rcsb.org", untyped(value=True)),
        ("data.rcsb.org", untyped("443")),
        (untyped(b"data.rcsb.org"), 443),
    ],
)
def test_an_origin_is_canonical(host: str, port: int) -> None:
    """A host that is not a lowercase hostname, or a port out of range, is misuse.

    The message shows neither, since neither has passed a check.
    """
    with raises_exactly(
        InternalError,
        "an origin's host must be a lowercase hostname, and its port a number"
        " from 1 to 65535",
    ):
        UrlOrigin(host, port)


# RFC 3986, section 5.4, with its base `http://a/b/c/d;p?q` moved to `https`
# and an allowed host. Each target is the path and the query.
BASE = "https://data.rcsb.org/b/c/d;p?q"

RFC_NORMAL = [
    ("g", "/b/c/g"),
    ("./g", "/b/c/g"),
    ("g/", "/b/c/g/"),
    ("/g", "/g"),
    ("?y", "/b/c/d;p?y"),
    ("g?y", "/b/c/g?y"),
    ("#s", "/b/c/d;p?q"),
    ("g#s", "/b/c/g"),
    ("g?y#s", "/b/c/g?y"),
    (";x", "/b/c/;x"),
    ("g;x", "/b/c/g;x"),
    ("g;x?y#s", "/b/c/g;x?y"),
    ("", "/b/c/d;p?q"),
    (".", "/b/c/"),
    ("./", "/b/c/"),
    ("..", "/b/"),
    ("../", "/b/"),
    ("../g", "/b/g"),
    ("../..", "/"),
    ("../../", "/"),
    ("../../g", "/g"),
]
"""The normal examples of RFC 3986, section 5.4.1, but `//g`."""

RFC_ABNORMAL = [
    ("../../../g", "/g"),
    ("../../../../g", "/g"),
    ("/./g", "/g"),
    ("/../g", "/g"),
    ("g.", "/b/c/g."),
    (".g", "/b/c/.g"),
    ("g..", "/b/c/g.."),
    ("..g", "/b/c/..g"),
    ("./../g", "/b/g"),
    ("./g/.", "/b/c/g/"),
    ("g/./h", "/b/c/g/h"),
    ("g/../h", "/b/c/h"),
    ("g;x=1/./y", "/b/c/g;x=1/y"),
    ("g;x=1/../y", "/b/c/y"),
    ("g?y/./x", "/b/c/g?y/./x"),
    ("g?y/../x", "/b/c/g?y/../x"),
    ("g#s/./x", "/b/c/g"),
    ("g#s/../x", "/b/c/g"),
]
"""The abnormal examples of RFC 3986, section 5.4.2, but `http:g`."""

OTHER_HOPS = [
    ("https://search.rcsb.org/x?y=1", SEARCH, "/x?y=1"),
    ("//localhost:8443/x", LOCAL, "/x"),
    ("//DATA.rcsb.org./x", DATA, "/x"),
    ("https://data.rcsb.org", DATA, "/"),
    ("?", DATA, "/b/c/d;p"),
    ("/a:b", DATA, "/a:b"),
    (":x", DATA, "/b/c/:x"),
    ("./g:h", DATA, "/b/c/g:h"),
    ("/%2E%2E/g", DATA, "/g"),
    ("/\u00e9?\u00e9", DATA, "/%C3%A9?%C3%A9"),
]
"""More references, each with the origin and target that it resolves to."""


@pytest.mark.parametrize(("location", "target"), RFC_NORMAL + RFC_ABNORMAL)
def test_a_redirect_resolves_as_rfc_3986_says(location: str, target: str) -> None:
    """Each of the RFC's examples resolves to the RFC's answer."""
    hop = resolve_redirect(parse_url(BASE, ALLOWED), location, ALLOWED)
    assert (hop.origin, hop.target) == (DATA, target)


@pytest.mark.parametrize(("location", "origin", "target"), OTHER_HOPS)
def test_a_redirect_may_reach_any_allowed_origin(
    location: str, origin: UrlOrigin, target: str
) -> None:
    """An absolute or network-path reference names its own origin."""
    hop = resolve_redirect(parse_url(BASE, ALLOWED), location, ALLOWED)
    assert (hop.origin, hop.target) == (origin, target)


def test_a_relative_redirect_keeps_the_current_port() -> None:
    """A reference without an authority stays on the current origin, port and all."""
    current = parse_url("https://localhost:8443/a/b?q=1", ALLOWED)
    assert resolve_redirect(current, "c", ALLOWED).text == "https://localhost:8443/a/c"
    assert (
        resolve_redirect(current, "", ALLOWED).text == "https://localhost:8443/a/b?q=1"
    )


@pytest.mark.parametrize(
    ("location", "shown", "reason"),
    [
        ("http://data.rcsb.org/", "http://data.rcsb.org/", WRONG_SCHEME),
        ("http:g", "http:g", WRONG_SCHEME),
        ("g:/x/..", "g:/x/..", WRONG_SCHEME),
        ("g:/x:y", "g:/x:y", WRONG_SCHEME),
        ("HTTPS://data.rcsb.org/", "HTTPS://data.rcsb.org/", WRONG_SCHEME),
        ("ftp://data.rcsb.org/", "ftp://data.rcsb.org/", WRONG_SCHEME),
        ("https:g", "https:g", NOT_ABSOLUTE),
        ("https:/g", "https:/g", NOT_ABSOLUTE),
        ("//g", "https://g/", NOT_ALLOWED),
        ("//evil.example/", "https://evil.example/", NOT_ALLOWED),
        (
            "https://evil.example/a?token=secret",
            "https://evil.example/a?token=REDACTED",
            NOT_ALLOWED,
        ),
        ("//data.rcsb.org:8443/", "https://data.rcsb.org:8443/", NOT_ALLOWED),
        ("//user:pass@data.rcsb.org/", "https://data.rcsb.org/", USER_INFO),
        ("//[::1]/", "https://[::1]/", ADDRESS),
        ("//192.0.2.1/", "https://192.0.2.1/", ADDRESS),
        ("//", "https://", EMPTY_HOST),
        ("///x", "https:///x", EMPTY_HOST),
        ("//data.rcsb.org:x/", "https://data.rcsb.org:x/", BAD_PORT),
        ("//d\u0430ta.rcsb.org/", "https://d%D0%B0ta.rcsb.org/", NOT_ASCII),
        ("//data%2Ercsb.org/", "https://data%2Ercsb.org/", ENCODED_HOST),
        ("//data.rcsb.org../", "https://data.rcsb.org../", NOT_A_NAME),
        ("/a%zz", "https://data.rcsb.org/a%zz", BAD_ESCAPE),
        ("/a b", "/a%20b", CONTROL),
        ("/ok#\r\nSet-Cookie: x", "/ok", CONTROL),
        ("\\\\evil.example/", "\\\\evil.example/", BACKSLASH),
        ("/\udc80", "/%ED%B2%80", SURROGATE),
    ],
)
def test_a_redirect_that_breaks_a_rule_is_refused(
    location: str, shown: str, reason: str
) -> None:
    """A hop is refused as an upstream error, with its target shown redacted."""
    current = parse_url(BASE, ALLOWED)
    with raises_exactly(
        RedirectRefusedError, f'the redirect to "{shown}" is refused: {reason}'
    ):
        resolve_redirect(current, location, ALLOWED)


def test_a_refused_redirect_carries_its_redacted_target() -> None:
    """The error's URL is the redacted target, and the client adds the attempts."""
    current = parse_url(BASE, ALLOWED)
    with pytest.raises(RedirectRefusedError) as caught:
        resolve_redirect(current, "//evil.example/?sig=secret", ALLOWED)
    assert caught.value.url == "https://evil.example/?sig=REDACTED"
    assert caught.value.attempts_used == 0


CANARY = "Kq7Zx"
"""A value that the URL pieces below cannot form by chance."""

REDACTED = [
    ("https://data.rcsb.org/a", (), "https://data.rcsb.org/a"),
    # User-info in each form that RFC 3986 or the WHATWG URL standard reads.
    (f"https:\\\\u:{CANARY}@h/", (), "https:\\\\h/"),
    (f"https:/\\u:{CANARY}@h/", (), "https:/\\h/"),
    (f"https:u:{CANARY}@h/", (), "h/"),
    (f"https:/u:{CANARY}@h/", (), "https:/h/"),
    (f"https:///u:{CANARY}@h/", (), "https:///h/"),
    (f"\\\\u:{CANARY}@h/a", (), "\\\\h/a"),
    (f"u:{CANARY}@h", (), "h"),
    # A password with a raw `/`, `?`, or `#`, as a proxy setting's may hold.
    (f"http://user:pa/{CANARY}@proxy.example:8080", (), "http://proxy.example:8080"),
    (
        f"http://user:{CANARY}/{CANARY}@proxy.example/a?k=v",
        (),
        "http://proxy.example/a?k=REDACTED",
    ),
    (f"http://user:pa?{CANARY}@proxy.example:8080", (), "http://?REDACTED"),
    (
        f"http://user:{CANARY}?{CANARY}@proxy.example/?k=v",
        (),
        "http://?REDACTED",
    ),
    (f"http://user:pa#{CANARY}@proxy.example:8080", (), "http://"),
    (f"http://user:{CANARY}?a#{CANARY}@proxy.example", (), "http://"),
    # An `@` in a path, a query, or a fragment, which costs the host.
    ("https://h/a@b?k=v", (), "https://b?k=REDACTED"),
    (f"https://h/?e=a@b&token={CANARY}", (), "https://?REDACTED&token=REDACTED"),
    (f"https://h/?e=a@b&token={CANARY}#f", (), "https://?REDACTED&token=REDACTED"),
    (f"https://h/a?k={CANARY}#x@y", (), "https://"),
    ("https://h/a#x@y", (), "https://"),
    # An `@` in a query value, whose rest may be the value's end.
    (f"https://h/?q=a@{CANARY}=1", (), "https://?REDACTED"),
    (f"https://h/?next=x@{CANARY}=y&page=1", ("page",), "https://?REDACTED&page=1"),
    (f"https://h/?next=x@{CANARY};k={CANARY}", (), "https://?REDACTED"),
    (f"https://h/?a=1&b=x@{CANARY}#f&c", (), "https://?REDACTED"),
    # A fragment after such a value, which none of it may pass for the query.
    (f"https://h/?a=1&b=x@y#f&{CANARY}=1", (), "https://?REDACTED"),
    (f"https://h/?a=1&b=x@y#f;{CANARY}=1", (), "https://?REDACTED"),
    (f"https://h/?a=1&b=x@y&c=2#f&{CANARY}=1", (), "https://?REDACTED&c=REDACTED"),
    # A name sent with an empty value may be a key.
    (f"https://h/a?{CANARY}=", (), "https://h/a?REDACTED"),
    ("https://u:p@h/a", (), "https://h/a"),
    ("https://u@h", (), "https://h"),
    ("https://a@b@h/x@y", (), "https://y"),
    ("https://u@h?k=v", (), "https://h?k=REDACTED"),
    ("//u:p@h/a", (), "//h/a"),
    ("HTTPS://u@h/", (), "HTTPS://h/"),
    ("x+y.z://u@h", (), "x+y.z://h"),
    ("https://u:p\\@h/a", (), "https://h/a"),
    ("https://h\\u:p@x/a", (), "https://x/a"),
    ("mailto:u@h", (), "h"),
    ("path@x?y=1", (), "x?y=REDACTED"),
    ("https://h/a#frag", (), "https://h/a"),
    ("https://h/a#x?y=z", (), "https://h/a"),
    ("https://h/a?k=v#x?y=z", (), "https://h/a?k=REDACTED"),
    ("https://h/a?k=v", (), "https://h/a?k=REDACTED"),
    ("https://h/a?k=v&page=2", ("page",), "https://h/a?k=REDACTED&page=2"),
    # A query splits at `&` alone, so a `;` and what follows are a value.
    ("https://h/a?k=v;t=w", (), "https://h/a?k=REDACTED"),
    (f"https://h/?k=a;{CANARY}=b", (), "https://h/?k=REDACTED"),
    ("https://h/?;k=b&page=2", ("page",), "https://h/?;k=REDACTED&page=2"),
    ("https://h/?page=1;k=v", ("page",), "https://h/?page=1;k=v"),
    ("https://h/a?k=v&k=w", (), "https://h/a?k=REDACTED&k=REDACTED"),
    ("https://h/a?bare", (), "https://h/a?REDACTED"),
    ("https://h/a?page", ("page",), "https://h/a?page"),
    ("https://h/a?k=", (), "https://h/a?REDACTED"),
    ("https://h/a?page=", ("page",), "https://h/a?page="),
    ("https://h/a?=", (), "https://h/a?REDACTED"),
    ("https://h/a?=v", (), "https://h/a?=REDACTED"),
    ("https://h/a?k=v=w", (), "https://h/a?k=REDACTED"),
    ("https://h/a?", (), "https://h/a?"),
    ("https://h/a?&&", (), "https://h/a?&&"),
    ("https://h/a?&;", (), "https://h/a?&REDACTED"),
    ("https://h/a?p%61ge=1", ("page",), "https://h/a?p%61ge=REDACTED"),
    ("https://h/a?page=1&x", ("page", "x"), "https://h/a?page=1&x"),
    ("/path?token=x", (), "/path?token=REDACTED"),
    ("?token=x", (), "?token=REDACTED"),
    ("https://h/a b\n\x00\u00e9", (), "https://h/a%20b%0A%00%C3%A9"),
    ("https://h/\ud800", (), "https://h/%ED%A0%80"),
    ("https://h/!~", (), "https://h/!~"),
    ("", (), ""),
]
"""Each URL, the parameters marked safe, and the redacted form."""


@pytest.mark.parametrize(("url", "safe", "expected"), REDACTED)
def test_the_redactor(url: str, safe: tuple[str, ...], expected: str) -> None:
    """User-info and the fragment go, and each unsafe query value is marked."""
    assert redact(url, frozenset(safe)) == expected


def test_no_parameter_is_safe_by_default() -> None:
    """With no safe parameters, every query value is marked."""
    assert redact("https://h/?page=1") == "https://h/?page=REDACTED"


_PIECE = st.text(alphabet=string.ascii_lowercase + "/.-", max_size=8)


@given(
    host=_PIECE,
    path=_PIECE,
    names=st.lists(st.text(alphabet=string.ascii_lowercase, min_size=1, max_size=4)),
    safe=st.lists(st.text(alphabet=string.ascii_lowercase, min_size=1, max_size=4)),
)
def test_no_secret_survives_the_redactor(
    host: str, path: str, names: list[str], safe: list[str]
) -> None:
    """A canary in the user-info, an unsafe query value, or the fragment is gone.

    It is gone in its raw and its percent-encoded forms, and the result is
    printable ASCII with no space, and redacting it again changes nothing.
    """
    unsafe = [name for name in names if name not in safe]
    query = "&".join(f"{name}={CANARY}" for name in unsafe)
    url = f"https://user:{CANARY}@{host}/{path}?{query}#{CANARY}"
    shown = redact(url, frozenset(safe))
    assert CANARY not in shown
    assert all("!" <= char <= "~" for char in shown)
    assert redact(shown, frozenset(safe)) == shown


@given(
    start=st.sampled_from(
        [
            "https://",
            "http://",
            "https:",
            "https:/",
            "https:///",
            "https:\\\\",
            "https:/\\",
            "//",
            "\\\\",
            "",
            "HTTPS://",
            "x+y:",
        ]
    ),
    separator=st.sampled_from(["", "/", "?", "#", "\\", ":", "@", "%40"]),
    host=_PIECE,
    tail=st.sampled_from(["", "/a", "/a?k=v", "?k=v", "#f", ":8080", "/a@b?k=v"]),
)
def test_no_user_info_survives_the_redactor_in_any_form(
    start: str, separator: str, host: str, tail: str
) -> None:
    """A canary in a password, before and after any separator, is gone.

    The forms are those of RFC 3986 and of the WHATWG URL standard, and a
    password that holds a raw separator or `@`, as a proxy setting's may. The
    result is printable ASCII, and redacting it again changes nothing.
    """
    url = f"{start}user:{CANARY}{separator}{CANARY}@{host}{tail}"
    shown = redact(url)
    assert CANARY not in shown
    assert all("!" <= char <= "~" for char in shown)
    assert redact(shown) == shown


@given(st.text())
def test_the_redactor_takes_any_string(text: str) -> None:
    """Any string comes back as printable ASCII with no space, and no `#`."""
    shown = redact(text)
    assert all("!" <= char <= "~" for char in shown)
    assert "#" not in shown
    assert redact(shown) == shown


_SEGMENT = st.sampled_from(
    [
        "a",
        "B",
        ".",
        "..",
        "",
        "%2E",
        "%2e%2E",
        "%41",
        "%7e",
        "%2F",
        "%25",
        "\u00e9",
        "{x}",
        "!$&'()*+,;=:@",
        "[1]",
        "~-_",
        '"<>^`|',
    ]
)
_QUERY_PIECE = st.sampled_from(
    ["a=1", "b", "=", "&", ";", "?", "/", "%2F", "\u00e9", "[x]", "{y}", '"', "c=%20"]
)


@given(
    authority=st.sampled_from(
        [
            "data.rcsb.org",
            "DATA.rcsb.org",
            "data.rcsb.org.",
            "data.rcsb.org:443",
            "search.rcsb.org",
            "localhost:8443",
            "LOCALHOST.:08443",
        ]
    ),
    segments=st.lists(_SEGMENT, max_size=6),
    query=st.none() | st.lists(_QUERY_PIECE, max_size=6).map("".join),
    fragment=st.none() | st.text(alphabet="abc?#/", max_size=4),
)
def test_a_parsed_url_is_what_the_library_sends(
    authority: str, segments: list[str], query: str | None, fragment: str | None
) -> None:
    """The canonical parts are a fixed point, of the parser and of the library.

    Parsing the rebuilt URL gives the same parts back, and the HTTP library,
    given the parts as components, sends exactly the checked target to the
    checked origin, so what is checked is what is sent.
    """
    url = f"https://{authority}/" + "/".join(segments)
    if query is not None:
        url += f"?{query}"
    if fragment is not None:
        url += f"#{fragment}"
    parsed = parse_url(url, ALLOWED)
    assert parse_url(parsed.text, ALLOWED) == parsed
    assert all("!" <= char <= "~" for char in parsed.text)
    sent = httpx2.URL(
        scheme=SCHEME,
        host=parsed.origin.host,
        port=parsed.origin.port,
        path=parsed.path,
        query=parsed.query.encode("ascii") if parsed.query else None,
    )
    assert sent.raw_path == parsed.target.encode("ascii")
    assert (sent.scheme, sent.host, sent.port or DEFAULT_PORT) == (
        SCHEME,
        parsed.origin.host,
        parsed.origin.port,
    )
    assert str(sent) == parsed.text


@given(
    segments=st.lists(_SEGMENT, max_size=6),
    reference=st.lists(_SEGMENT, max_size=6).map("/".join),
    query=st.none() | st.lists(_QUERY_PIECE, max_size=4).map("".join),
)
def test_a_resolved_redirect_is_canonical(
    segments: list[str], reference: str, query: str | None
) -> None:
    """A hop's URL is a fixed point of the parser, as a first request's is."""
    current = parse_url("https://data.rcsb.org/" + "/".join(segments), ALLOWED)
    # A leading `./` keeps the reference relative: it can then name neither a
    # scheme nor an authority.
    location = f"./{reference}" if query is None else f"./{reference}?{query}"
    hop = resolve_redirect(current, location, ALLOWED)
    assert parse_url(hop.text, ALLOWED) == hop
    assert not any(segment in {".", ".."} for segment in hop.path.split("/"))


# Proxy URLs, by the second parser and its own rules.

NOT_A_PROXY = "it does not start with http:// or https://"
TRAILER = "something follows its host and port: a path, a query, or a fragment"
BAD_USER_INFO = "its user-info is not percent-encoded as RFC 3986 asks"
NOT_UTF8 = "its user-info does not decode as UTF-8"
NO_USER = "its user-info names no user"
RAW_IN_USER_INFO = "its user-info holds a /, ?, or # that is not percent-encoded"
BAD_USER = (
    "its user holds a colon or a control character, which Basic authentication"
    " cannot carry"
)
CONTROL_AFTER_COLON = (
    "its password holds a control character, which Basic authentication cannot carry"
)
NOT_IPV6 = "its host in brackets is not an IPv6 address"
NOT_PROXY_HOST = "its host is neither a hostname nor an IP address"

HTTP = ProxyScheme.HTTP
HTTPS = ProxyScheme.HTTPS

PROXIES = [
    # The scheme's own port, or the one stated, from 1 to 65535.
    ("http://proxy.example:3128", HTTP, "proxy.example", 3128, None, None),
    ("http://proxy.example", HTTP, "proxy.example", 80, None, None),
    ("https://proxy.example", HTTPS, "proxy.example", 443, None, None),
    ("http://proxy.example/", HTTP, "proxy.example", 80, None, None),
    ("https://proxy.example:443/", HTTPS, "proxy.example", 443, None, None),
    ("http://proxy.example:1", HTTP, "proxy.example", 1, None, None),
    ("http://proxy.example:65535", HTTP, "proxy.example", 65535, None, None),
    ("http://proxy.example:03128", HTTP, "proxy.example", 3128, None, None),
    # A hostname in any case, with one trailing dot.
    ("http://PROXY.Example.:8080/", HTTP, "proxy.example", 8080, None, None),
    ("http://localhost:3128", HTTP, "localhost", 3128, None, None),
    ("http://1a.example", HTTP, "1a.example", 80, None, None),
    # An IP literal: IPv4 in dotted decimal, or IPv6 in brackets.
    ("http://10.0.0.1", HTTP, "10.0.0.1", 80, None, None),
    ("https://192.0.2.255:8443", HTTPS, "192.0.2.255", 8443, None, None),
    ("http://[::1]", HTTP, "::1", 80, None, None),
    ("http://[2001:DB8::1]:3128", HTTP, "2001:db8::1", 3128, None, None),
    ("http://[::ffff:192.0.2.1]/", HTTP, "::ffff:192.0.2.1", 80, None, None),
    # User-info, which is split, then percent-decoded.
    ("http://user@proxy.example", HTTP, "proxy.example", 80, "user", None),
    ("http://user:@proxy.example", HTTP, "proxy.example", 80, "user", ""),
    ("http://user:pass@10.0.0.1:3128", HTTP, "10.0.0.1", 3128, "user", "pass"),
    ("http://user:a:b@proxy.example", HTTP, "proxy.example", 80, "user", "a:b"),
    (
        "http://u%40x:p%3Aa%25ss@proxy.example",
        HTTP,
        "proxy.example",
        80,
        "u@x",
        "p:a%ss",
    ),
    ("http://%C3%A9:%e2%82%AC@[::1]", HTTP, "::1", 80, "\u00e9", "\u20ac"),
    (
        "http://u-._~!$&'()*+,;=:p@proxy.example",
        HTTP,
        "proxy.example",
        80,
        "u-._~!$&'()*+,;=",
        "p",
    ),
]
"""Each accepted proxy URL, with its scheme, host, port, user, and password."""


@pytest.mark.parametrize(("value", "expected"), [(row[0], row[1:]) for row in PROXIES])
def test_a_proxy_url_comes_back_in_parts(
    value: str,
    expected: tuple[ProxyScheme, str, int, str | None, str | None],
) -> None:
    """The scheme, the canonical host, the port, and the decoded user-info."""
    scheme, host, port, username, password = expected
    proxy = parse_proxy(value, source="HTTPS_PROXY")
    assert (proxy.scheme, proxy.host, proxy.port) == (scheme, host, port)
    assert type(proxy.scheme) is ProxyScheme
    if username is None:
        assert proxy.credentials is None
    else:
        assert proxy.credentials == ProxyCredentials(username, password)
    assert proxy == ProxyUrl(scheme, host, port, proxy.credentials)


REFUSED_PROXIES = [
    # Control characters, white space, a lone surrogate, and a backslash.
    ("http://pro xy", CONTROL),
    (" http://proxy.example", CONTROL),
    ("http://proxy.example\n", CONTROL),
    ("http://proxy.example\x00", CONTROL),
    ("http://proxy.example\\x", BACKSLASH),
    ("http://u:p\\@proxy.example", BACKSLASH),
    ("http://\ud800", SURROGATE),
    # No scheme, which is never read as http://, or another scheme.
    ("proxy.example:3128", NOT_A_PROXY),
    ("proxy.example", NOT_A_PROXY),
    ("//proxy.example", NOT_A_PROXY),
    ("http:/proxy.example", NOT_A_PROXY),
    ("http:proxy.example", NOT_A_PROXY),
    ("http", NOT_A_PROXY),
    ("", NOT_A_PROXY),
    ("HTTP://proxy.example", NOT_A_PROXY),
    ("Https://proxy.example", NOT_A_PROXY),
    ("socks5://proxy.example", NOT_A_PROXY),
    ("ftp://proxy.example", NOT_A_PROXY),
    ("user:pass@http://proxy.example", NOT_A_PROXY),
    # Anything after the host and port but one `/`.
    ("http://proxy.example/x", TRAILER),
    ("http://proxy.example//", TRAILER),
    ("http://proxy.example://x", TRAILER),
    ("https://http://proxy.example", TRAILER),
    ("http://proxy.example?x=1", TRAILER),
    ("http://proxy.example/?", TRAILER),
    ("http://proxy.example#x", TRAILER),
    ("http://proxy.example#", TRAILER),
    ("http://u:p/w@proxy.example", RAW_IN_USER_INFO),
    ("http://u:p?w@proxy.example", RAW_IN_USER_INFO),
    ("http://u:p#w@proxy.example", RAW_IN_USER_INFO),
    ("http://us/er@proxy.example:3128", RAW_IN_USER_INFO),
    ("http://proxy.example/a@b", RAW_IN_USER_INFO),
    # User-info that is not percent-encoded, is not UTF-8, or names no user.
    ("http://a@b@proxy.example", BAD_USER_INFO),
    ("http://u%@proxy.example", BAD_USER_INFO),
    ("http://u%2@proxy.example", BAD_USER_INFO),
    ("http://u%zz@proxy.example", BAD_USER_INFO),
    ("http://u[x]@proxy.example", BAD_USER_INFO),
    ('http://u"@proxy.example', BAD_USER_INFO),
    ("http://\u00e9@proxy.example", BAD_USER_INFO),
    ("http://%FF@proxy.example", NOT_UTF8),
    ("http://u:%C3@proxy.example", NOT_UTF8),
    ("http://@proxy.example", NO_USER),
    ("http://:pw@proxy.example", NO_USER),
    ("http://:@proxy.example", NO_USER),
    # A user or a password that Basic authentication cannot carry.
    ("http://a%3Ab:pw@proxy.example", BAD_USER),
    ("http://a%0Ab@proxy.example", BAD_USER),
    ("http://a%7F@proxy.example", BAD_USER),
    ("http://a%C2%85@proxy.example", BAD_USER),
    ("http://u:p%0Aw@proxy.example", CONTROL_AFTER_COLON),
    ("http://u:%00@proxy.example", CONTROL_AFTER_COLON),
    ("http://u:%C2%9F@proxy.example", CONTROL_AFTER_COLON),
    # A host in brackets that is not an IPv6 address, or has a zone.
    ("http://[::1", NOT_IPV6),
    ("http://[]", NOT_IPV6),
    ("http://[::g]", NOT_IPV6),
    ("http://[192.0.2.1]", NOT_IPV6),
    ("http://[proxy.example]", NOT_IPV6),
    ("http://[fe80::1%25eth0]", NOT_IPV6),
    # A port that is not a number from 1 to 65535.
    ("http://proxy.example:", BAD_PORT),
    ("http://proxy.example:0", BAD_PORT),
    ("http://proxy.example:65536", BAD_PORT),
    ("http://proxy.example:123456", BAD_PORT),
    ("http://proxy.example:+80", BAD_PORT),
    ("http://proxy.example:3128:1", BAD_PORT),
    ("http://proxy.example:\uff18\uff10", BAD_PORT),
    ("http://[::1]x", BAD_PORT),
    ("http://[::1]:", BAD_PORT),
    ("http://[::1]:0", BAD_PORT),
    ("http://[::1]]", BAD_PORT),
    ("http://[::1]:80]", BAD_PORT),
    # A host that is neither a hostname nor an IP literal in a form allowed.
    ("http://", NOT_PROXY_HOST),
    ("http://:3128", NOT_PROXY_HOST),
    ("http://user@", NOT_PROXY_HOST),
    ("http://10.0.0.256", NOT_PROXY_HOST),
    ("http://127.1", NOT_PROXY_HOST),
    ("http://010.0.0.1", NOT_PROXY_HOST),
    ("http://0x7f.0.0.1", NOT_PROXY_HOST),
    ("http://2130706433", NOT_PROXY_HOST),
    ("http://192.0.2.1.", NOT_PROXY_HOST),
    ("http://::1", NOT_PROXY_HOST),
    ("http://proxy..example", NOT_PROXY_HOST),
    ("http://proxy.example..", NOT_PROXY_HOST),
    ("http://-proxy.example", NOT_PROXY_HOST),
    ("http://proxy_x.example", NOT_PROXY_HOST),
    ("http://proxy%2Eexample", NOT_PROXY_HOST),
    ("http://\u212aey.example", NOT_PROXY_HOST),
    ("http://d\u0430ta.example", NOT_PROXY_HOST),
]
"""Each refused proxy URL, with the rule it breaks."""


@pytest.mark.parametrize(("value", "reason"), REFUSED_PROXIES)
def test_a_proxy_url_that_breaks_a_rule_is_refused(value: str, reason: str) -> None:
    """A setting that cannot be used, naming the source and the rule."""
    with raises_exactly(
        SettingUnusableError, f"the proxy URL in HTTPS_PROXY cannot be used: {reason}"
    ):
        parse_proxy(value, source="HTTPS_PROXY")


def test_the_message_names_the_source_it_is_given() -> None:
    """The caller says where the value came from."""
    with raises_exactly(
        SettingUnusableError,
        f"the proxy URL in all_proxy cannot be used: {NOT_A_PROXY}",
    ):
        parse_proxy("proxy.example:3128", source="all_proxy")


def test_the_schemes_of_a_proxy() -> None:
    """Two, each with its own port."""
    assert [scheme.value for scheme in ProxyScheme] == ["http", "https"]


def _canary_forms() -> list[str]:
    # The canary as written, percent-encoded, and in the base64 of an
    # authorization header.
    encoded = "".join(f"%{byte:02X}" for byte in PROXY_CANARY.encode())
    basic = base64.b64encode(f"user:{PROXY_CANARY}".encode()).decode()
    return [PROXY_CANARY, encoded, urllib.parse.quote(PROXY_CANARY), basic]


PROXY_CANARY = "Kq7Zx-proxy-secret"
"""A secret that a proxy's user-info holds, which nothing may show."""


@pytest.mark.parametrize(
    "value",
    [
        f"http://user:{PROXY_CANARY}@proxy.example:3128",
        f"http://{PROXY_CANARY}@proxy.example",
        f"http://{PROXY_CANARY}:{PROXY_CANARY}@[::1]",
        "http://user:"
        + "".join(f"%{byte:02X}" for byte in PROXY_CANARY.encode())
        + "@proxy.example",
    ],
)
def test_accepted_user_info_shows_in_no_repr(value: str) -> None:
    """Neither the proxy nor its credentials show the user or the password."""
    proxy = parse_proxy(value, source="HTTPS_PROXY")
    assert proxy.credentials is not None
    assert PROXY_CANARY in {proxy.credentials.username, proxy.credentials.password}
    for shown in (
        repr(proxy),
        str(proxy),
        repr(proxy.credentials),
        str(proxy.credentials),
    ):
        assert "ProxyCredentials(hidden)" in shown
        for form in _canary_forms():
            assert form not in shown


@pytest.mark.parametrize(
    "value",
    [
        f"http://user:{PROXY_CANARY}@proxy.example:99999",
        f"http://user:{PROXY_CANARY}@proxy.example/path",
        f"http://user:{PROXY_CANARY}/x@proxy.example",
        f"http://user:{PROXY_CANARY}#x@proxy.example",
        f"http://user:{PROXY_CANARY}?x@proxy.example",
        f"http://user:{PROXY_CANARY}%@proxy.example",
        f"http://user:{PROXY_CANARY}%FF@proxy.example",
        f"http://:{PROXY_CANARY}@proxy.example",
        f"http://user:{PROXY_CANARY}@[::1",
        f"http://user:{PROXY_CANARY}@10.0.0.256",
        f"http://user:{PROXY_CANARY} @proxy.example",
        f"http://user:{PROXY_CANARY}\\@proxy.example",
        f"proxy.example:3128@user:{PROXY_CANARY}",
        f"HTTP://user:{PROXY_CANARY}@proxy.example",
    ],
)
def test_refused_user_info_shows_in_no_message(value: str) -> None:
    """A refusal describes the fault and holds no part of the value."""
    with pytest.raises(SettingUnusableError) as caught:
        parse_proxy(value, source="HTTPS_PROXY")
    shown = f"{caught.value!s} {caught.value!r} {caught.value.args!r}"
    for form in _canary_forms():
        assert form not in shown
    assert "proxy.example" not in shown


@given(
    before=st.text(alphabet="ab:%@/?#[]. \\", max_size=6),
    after=st.text(alphabet="ab:%@/?#[]. \\", max_size=6),
    scheme=st.sampled_from(["http://", "https://", "HTTP://", "", "socks5://"]),
    host=st.sampled_from(
        ["proxy.example", "[::1]", "10.0.0.1", "proxy.example:3128", ""]
    ),
)
def test_no_canary_in_user_info_ever_shows(
    scheme: str, before: str, after: str, host: str
) -> None:
    """Accepted or refused, the user-info of the value is never shown."""
    value = f"{scheme}{before}{PROXY_CANARY}{after}@{host}"
    try:
        shown = repr(parse_proxy(value, source="HTTPS_PROXY"))
    except SettingUnusableError as error:
        shown = f"{error!s} {error!r}"
    for form in _canary_forms():
        assert form not in shown


@pytest.mark.parametrize(
    ("url", "safe", "expected"),
    [
        ("https://data.rcsb.org/a/b", (), "/a/b"),
        ("https://data.rcsb.org", (), "/"),
        ("https://data.rcsb.org/a?k=v&page=2", ("page",), "/a?k=REDACTED&page=2"),
        ("https://data.rcsb.org/a?k=", (), "/a?REDACTED"),
        ("https://data.rcsb.org//u@h/p?k=v", (), "//u@h/p?k=REDACTED"),
        ("https://data.rcsb.org/x@y?e=a@b&t=v", (), "/x@y?e=REDACTED&t=REDACTED"),
    ],
)
def test_a_target_is_redacted_as_a_path_and_a_query(
    url: str, safe: tuple[str, ...], expected: str
) -> None:
    """A parsed URL's target keeps its path whole, even with `//` or `@` in it."""
    parsed = parse_url(url, ALLOWED)
    assert redact_target(parsed, frozenset(safe)) == expected
    assert redact_target(parsed) == redact_target(parsed, frozenset())


def test_a_parsed_url_with_an_at_shows_its_host() -> None:
    """Its `repr` is its origin and its redacted target, so no part is lost."""
    parsed = parse_url("https://data.rcsb.org//u@h/p?k=secret", ALLOWED)
    assert repr(parsed) == "ParsedUrl('https://data.rcsb.org//u@h/p?k=REDACTED')"


@pytest.mark.parametrize(
    ("text", "host", "port"),
    [
        ("https://data.rcsb.org", "data.rcsb.org", 443),
        ("https://localhost:8443", "localhost", 8443),
        ("https://a:1", "a", 1),
        ("https://a:65535", "a", 65535),
    ],
)
def test_the_text_of_an_origin_names_it(text: str, host: str, port: int) -> None:
    """The text that `str` writes reads back as the same origin."""
    assert origin_from_text(text) == UrlOrigin(host, port)


@pytest.mark.parametrize(
    "text",
    [
        "https://data.rcsb.org:443",
        "https://localhost:08443",
        "https://localhost:",
        "https://localhost:0",
        "https://localhost:65536",
        "https://localhost:8443/",
        "https://user@localhost",
        "https://Data.rcsb.org",
        "https://data.rcsb.org.",
        "https://192.0.2.1",
        "http://data.rcsb.org",
        "data.rcsb.org",
        "https://",
        "",
    ],
)
def test_other_text_names_no_origin(text: str) -> None:
    """Only the exact text of an origin names one."""
    assert origin_from_text(text) is None


@pytest.mark.parametrize("host", ["proxy.example", "10.0.0.1", "::1", "2001:db8::1"])
def test_a_proxy_s_host(host: str) -> None:
    """A hostname, an IPv4 address, or a lowercase IPv6 address."""
    assert is_proxy_host(host)
    assert is_proxy_host(
        parse_proxy(
            f"http://{host if ':' not in host else f'[{host}]'}", source="x"
        ).host
    )


@pytest.mark.parametrize(
    "host",
    [
        "Proxy.example",
        "proxy.example.",
        "2001:DB8::1",
        "[::1]",
        "proxy.example:80",
        "u@proxy.example",
        "fe80::1%eth0",
        "10.0.0.256",
        "",
    ],
)
def test_not_a_proxy_s_host(host: str) -> None:
    """Anything with more than a host, or a host in another form, is not one."""
    assert not is_proxy_host(host)


SMILES = "https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound/smiles/C[C@H](N)C(=O)O/cids/JSON"
"""A PubChem request by SMILES, which holds an `@`."""

SMILES_SHOWN = "https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound/smiles/C%5BC@H%5D(N)C(=O)O/cids/JSON"
"""The same, as provsnap sends it and shows it."""

EUTILS = (
    "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
    "?db=pubmed&email=me@example.org&tool=provsnap"
)
"""An E-utilities search with the `email=` parameter that NCBI asks for."""


@pytest.mark.parametrize(
    ("url", "safe", "expected"),
    [
        (SMILES, (), SMILES_SHOWN),
        (
            f"{SMILES}?smiles=C@C&page=2",
            ("page",),
            f"{SMILES_SHOWN}?smiles=REDACTED&page=2",
        ),
        (
            EUTILS,
            ("db", "tool"),
            (
                "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
                "?db=pubmed&email=REDACTED&tool=provsnap"
            ),
        ),
        ("https://Data.rcsb.org.:443/a/../x@y", (), "https://data.rcsb.org/x@y"),
        (
            "https://localhost:8443//u@h/p?k=v",
            (),
            "https://localhost:8443//u@h/p?k=REDACTED",
        ),
        ("https://user:secret@h/a?k=v", (), "https://h/a?k=REDACTED"),
        ("http://h/a@b?k=v", (), "http://b?k=REDACTED"),
        ("/a@b?k=v", (), "/b?k=REDACTED"),
        ("http://h/a?page=1&k=v", ("page",), "http://h/a?page=1&k=REDACTED"),
    ],
)
def test_a_url_that_parses_keeps_its_host_and_path(
    url: str, safe: tuple[str, ...], expected: str
) -> None:
    """A URL that parses is shown by its parts, and any other as `redact` shows it."""
    assert redact_url(url, frozenset(safe)) == expected


def test_a_parsed_url_is_shown_by_its_parts() -> None:
    """The parsed form and the text give the same redacted URL."""
    parsed = parse_url(SMILES, ALLOWED | {UrlOrigin("pubchem.ncbi.nlm.nih.gov")})
    assert redact_url(parsed) == redact_url(SMILES) == SMILES_SHOWN
    assert redact_url(parsed, frozenset({"page"})) == SMILES_SHOWN


@pytest.mark.parametrize(
    ("url", "shown"),
    [
        (SMILES, SMILES_SHOWN),
        (
            EUTILS,
            (
                "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
                "?db=REDACTED&email=REDACTED&tool=REDACTED"
            ),
        ),
        (f"{SMILES}x", f"{SMILES_SHOWN}x"),
    ],
)
def test_a_refused_url_that_parses_is_shown_with_its_host(url: str, shown: str) -> None:
    """An origin that is not allowed is named, even when the path holds an `@`."""
    with raises_exactly(
        UrlNotAllowedError, f'the URL "{shown}" is not allowed: {NOT_ALLOWED}'
    ):
        parse_url(url, ALLOWED)


def test_a_refused_hop_is_reported_with_its_own_host() -> None:
    """A hop to another host, whose path names an allowed one, names its own."""
    current = parse_url(BASE, ALLOWED)
    with raises_exactly(
        RedirectRefusedError,
        'the redirect to "https://evil.example/x@data.rcsb.org/entry" is refused:'
        f" {NOT_ALLOWED}",
    ):
        resolve_redirect(current, "https://evil.example/x@data.rcsb.org/entry", ALLOWED)


_VALUE_PIECE = st.sampled_from(
    ["a", "/", "?", "#", "@", "\\", ":", "=", ".", "%40", "%3F", "%23", "@@", "=@"]
)


@given(
    before=st.lists(_VALUE_PIECE, max_size=4).map("".join),
    after=st.lists(_VALUE_PIECE, max_size=4).map("".join),
    tail=st.sampled_from(
        [
            "",
            "&page=1",
            ";page=1",
            "#f",
            "&page=1#f@x",
            f"#f&{CANARY}=1",
            f"#;{CANARY}=1",
            f"#{CANARY}",
            f"&page=1#x&{CANARY}",
        ]
    ),
    safe=st.sampled_from([frozenset(), frozenset({"page"})]),
)
def test_no_query_value_survives_the_redactor(
    before: str, after: str, tail: str, safe: frozenset[str]
) -> None:
    """A canary in a query value is gone, whatever separators or `@` surround it."""
    url = f"https://h/p?k=v&name={before}{CANARY}{after}{tail}"
    shown = redact(url, safe)
    assert CANARY not in shown
    assert redact(shown, safe) == shown


PROXY_URL_MISUSE = (
    "a ProxyUrl holds a scheme, a host alone, a port from 1 to 65535, and"
    " credentials; make it with parse_proxy"
)
CREDENTIALS_MISUSE = (
    "a proxy's user is text that is not empty and holds no colon, and neither it"
    " nor a password holds a control character"
)


@pytest.mark.parametrize(
    ("scheme", "host", "port", "credentials"),
    [
        (ProxyScheme.HTTP, "proxy.example", 3128, None),
        (ProxyScheme.HTTPS, "10.0.0.1", 1, ProxyCredentials("user")),
        (ProxyScheme.HTTP, "2001:db8::1", 65535, ProxyCredentials("u", "p:w")),
    ],
)
def test_a_proxy_url_may_be_made_from_canonical_parts(
    scheme: ProxyScheme, host: str, port: int, credentials: ProxyCredentials | None
) -> None:
    """Parts that the parser would give make a proxy URL directly."""
    proxy = ProxyUrl(scheme, host, port, credentials)
    assert (proxy.scheme, proxy.host, proxy.port, proxy.credentials) == (
        scheme,
        host,
        port,
        credentials,
    )


@pytest.mark.parametrize(
    ("scheme", "host", "port", "credentials"),
    [
        (untyped("http"), "proxy.example", 80, None),
        (ProxyScheme.HTTP, "evil host/x?y", 80, None),
        (ProxyScheme.HTTP, "user:secret@proxy.example", 80, None),
        (ProxyScheme.HTTP, "proxy.example:80", 80, None),
        (ProxyScheme.HTTP, "[::1]", 80, None),
        (ProxyScheme.HTTP, "Proxy.example", 80, None),
        (ProxyScheme.HTTP, untyped(b"proxy.example"), 80, None),
        (ProxyScheme.HTTP, "proxy.example", 0, None),
        (ProxyScheme.HTTP, "proxy.example", 65536, None),
        (ProxyScheme.HTTP, "proxy.example", untyped(value=True), None),
        (ProxyScheme.HTTP, "proxy.example", 80, untyped(("user", "pw"))),
    ],
)
def test_a_proxy_url_holds_only_canonical_parts(
    scheme: ProxyScheme, host: str, port: int, credentials: ProxyCredentials | None
) -> None:
    """Parts that the parser would not give are misuse, and are not shown."""
    with raises_exactly(InternalError, PROXY_URL_MISUSE):
        ProxyUrl(scheme, host, port, credentials)


@pytest.mark.parametrize(
    ("username", "password"),
    [
        ("", None),
        ("a:b", None),
        ("a\nb", None),
        ("a\x7f", None),
        ("a\x85", None),
        ("user", "p\rw"),
        ("user", "\x00"),
        (untyped(b"user"), None),
        ("user", untyped(b"pw")),
    ],
)
def test_proxy_credentials_are_what_basic_authentication_carries(
    username: str, password: str | None
) -> None:
    """RFC 7617: a user with no colon, and no control character in either value."""
    with raises_exactly(InternalError, CREDENTIALS_MISUSE):
        ProxyCredentials(username, password)


def test_proxy_credentials_may_hold_any_other_text() -> None:
    """A colon in a password, and text beyond ASCII, are carried."""
    credentials = ProxyCredentials("\u00e9 user", "p:w \u20ac")
    assert (credentials.username, credentials.password) == ("\u00e9 user", "p:w \u20ac")
