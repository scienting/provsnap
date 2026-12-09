# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for the pure core URL rules in `provsnap._core.urls`.

Full hostile-URL, redirect-resolution, and redaction tables also run in
`tests/unit/net/test_urls.py` through the network wrappers; these tests pin
the pure core's explicit whitespace table and direct entry points.
"""

from provsnap._core.urls import (
    _CONTROLS,
    _WHITESPACE,
    ParsedUrl,
    UrlOrigin,
    character_problem,
    parse_https_url,
    redact_url,
    resolve_reference,
)


def test_controls_and_whitespace_match_all_unicode_whitespace() -> None:
    """Explicit `_CONTROLS | _WHITESPACE` covers every `str.isspace()` code point."""
    explicit = _CONTROLS | _WHITESPACE
    python_space = {chr(code) for code in range(0x110000) if chr(code).isspace()}
    assert python_space <= explicit
    assert _WHITESPACE.isdisjoint(_CONTROLS)


def test_parse_https_url_returns_canonical_parts_or_reason() -> None:
    """Valid HTTPS URLs canonicalize; invalid ones return a reason string."""
    parsed = parse_https_url("https://DATA.Rcsb.ORG:443/a/../b%7E?k=1#frag")
    assert parsed == ParsedUrl(UrlOrigin("data.rcsb.org"), "/b~", "k=1")
    assert isinstance(parsed, ParsedUrl)
    assert parsed.text == "https://data.rcsb.org/b~?k=1"
    assert redact_url(parsed) == "https://data.rcsb.org/b~?k=REDACTED"
    assert parse_https_url("http://data.rcsb.org/") == "its scheme is not https"
    assert character_problem("https://data.rcsb.org/\u3000") == (
        "it holds a control character or white space"
    )
    resolved = resolve_reference(parsed, "c?x=2")
    assert resolved == "https://data.rcsb.org/c?x=2"
