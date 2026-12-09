# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
r"""Self-tests for the Unicode-table guard in `tests/_guards/unicode_tables.py`.

Each test writes one synthetic core module into `tmp_path` and runs the
guard. The snippets are written as raw strings, so `\w` in a test reaches
the synthetic file as the two characters a regular expression would see.
"""

from pathlib import Path

import pytest

from _guards.synthetic import write_tree
from _guards.unicode_tables import (
    TABLE_METHODS,
    WHITESPACE_METHODS,
    find_unicode_table_violations,
)

# The rules' own lists, written out here, so that a method dropped from the
# guard's list fails a test instead of going unchecked.
CASE_AND_CLASS_METHODS = [
    *("upper", "lower", "casefold", "swapcase", "title", "capitalize"),
    *("isupper", "islower", "istitle", "isspace", "isalpha", "isalnum"),
    *("isdigit", "isdecimal", "isnumeric", "isidentifier", "isprintable"),
]
DEFAULT_WHITESPACE_METHODS = ["split", "rsplit", "strip", "lstrip", "rstrip"]


def test_the_lists_written_here_match_the_guards() -> None:
    """The written-out method lists are exactly the guard's."""
    assert sorted(CASE_AND_CLASS_METHODS) == sorted(TABLE_METHODS)
    assert sorted(DEFAULT_WHITESPACE_METHODS) == sorted(WHITESPACE_METHODS)


def _rules(tmp_path: Path, source: str, module: str = "_core/text.py") -> list[str]:
    write_tree(tmp_path, {f"src/provsnap/{module}": f"import re\n{source}\n"})
    return [
        f"{violation.line}:{violation.rule}"
        for violation in find_unicode_table_violations(tmp_path)
    ]


@pytest.mark.parametrize("method", CASE_AND_CLASS_METHODS)
def test_a_call_to_a_case_or_class_method_fails(tmp_path: Path, method: str) -> None:
    """Each method that reads the Unicode database fails on its line."""
    assert _rules(tmp_path, f"value.{method}()") == ["2:unicode-table-method"]


@pytest.mark.parametrize(
    "source",
    [
        "names.sort(key=str.casefold)",
        "list(map(str.upper, names))",
        "list(map(str.split, lines))",
        "str.upper(name)",
        "'literal'.lower()",
        "b'abc'.decode().title()",
    ],
)
def test_other_routes_to_a_table_method_fail(tmp_path: Path, source: str) -> None:
    """References through `str` and calls on `str` literals fail too."""
    assert _rules(tmp_path, source) == ["2:unicode-table-method"]


@pytest.mark.parametrize(
    "source",
    [
        *(f"value.{method}()" for method in DEFAULT_WHITESPACE_METHODS),
        "value.split(None)",
        "value.split(sep=None)",
        "value.split(maxsplit=1)",
        "value.rsplit(None, 1)",
        "value.strip(None)",
        "str.split(value)",
        "value.split(*arguments)",
        "value.splitlines()",
        "value.splitlines(keepends=True)",
    ],
)
def test_a_default_whitespace_split_or_strip_fails(tmp_path: Path, source: str) -> None:
    """Splitting or stripping at the default, Unicode whitespace fails."""
    assert _rules(tmp_path, source) == ["2:unicode-whitespace-default"]


@pytest.mark.parametrize(
    "source",
    [
        "import unicodedata",
        "from unicodedata import normalize",
        "import importlib\nimportlib.import_module('unicodedata')",
    ],
)
def test_importing_unicodedata_fails(tmp_path: Path, source: str) -> None:
    """`unicodedata` cannot be imported into the core in any form."""
    line = 1 + len(source.splitlines())
    assert _rules(tmp_path, source) == [f"{line}:unicodedata-import"]


@pytest.mark.parametrize(
    "source",
    [
        r"re.compile(r'\w+')",
        r"re.search(r'\d', text)",
        r"re.match(r'\s', text)",
        r"re.fullmatch(r'[a-z]+', text, re.IGNORECASE)",
        r"re.findall(r'\b\w', text)",
        r"re.finditer(r'\w', text, flags=re.MULTILINE)",
        r"re.split(r'\s+', text)",
        r"re.sub(r'\s', '', text)",
        r"re.subn(r'\s', '', text, 0, re.I)",
        r"re.compile(PATTERN)",
        r"re.compile(PATTERN, FLAGS)",
        r"re.compile(rf'{prefix}\w')",
        r"re.compile(r'x(?a:\w)')",
        r"re.compile(r'(?i)\w')",
        r"re.compile(*arguments)",
        r"regex.compile(r'\w')",
        r"compile(r'\w')",
    ],
)
def test_a_str_pattern_without_ascii_fails(tmp_path: Path, source: str) -> None:
    """A pattern that may be a `str`, without the ASCII flag, fails.

    The last two use `import re as regex` and `from re import compile`.
    """
    preamble = "import re as regex\nfrom re import compile\n"
    assert _rules(tmp_path, preamble + source) == ["4:regex-without-ascii"]


@pytest.mark.parametrize(
    "source",
    [
        r"re.compile(rb'\w+')",
        r"re.search(rb'\d', data)",
        r"re.compile(r'\w+', re.ASCII)",
        r"re.compile(r'\w+', flags=re.A | re.IGNORECASE)",
        r"re.split(r'\s+', text, 0, re.ASCII)",
        r"re.sub(r'\s', '', text, flags=re.RegexFlag.ASCII)",
        r"re.compile(r'(?a)\w+')",
        r"re.compile(r'(?ai)\w+')",
        r"re.compile(PATTERN, re.ASCII)",
        r"regex.compile(r'\w', regex.ASCII)",
        r"compile(r'\w', ASCII)",
        "value.split(',')",
        "value.split(sep='\\t', maxsplit=1)",
        "value.rsplit(',', 1)",
        "value.strip(' \\t')",
        "str.split(value, ',')",
        "value.translate(TABLE)",
        "value.isascii()",
        "value.encode('ascii')",
        "b'abc'.upper()",
        "bytes.upper(data)",
        "bytearray.lower(buffer)",
    ],
)
def test_ascii_only_text_handling_passes(tmp_path: Path, source: str) -> None:
    """Bytes patterns, the ASCII flag, explicit separators, and ASCII methods pass.

    A case method passes only on a receiver that is certainly bytes: the
    guard matches names, so `data.upper()` would fail whatever `data` is.
    """
    preamble = "import re as regex\nfrom re import ASCII, compile\n"
    assert _rules(tmp_path, preamble + source) == []


def test_the_rules_apply_only_to_the_core(tmp_path: Path) -> None:
    """The engine and adapters may use the Unicode database."""
    source = "import unicodedata\nname.upper()\nline.split()\nre.compile(r'\\w')"
    assert _rules(tmp_path, source, module="sources/rcsb.py") == []


def test_a_violation_names_the_file_the_line_and_the_rule(tmp_path: Path) -> None:
    """The message gives `path:line: rule:` and the reason."""
    write_tree(
        tmp_path, {"src/provsnap/_core/seq.py": "def f(s):\n    return s.upper()\n"}
    )
    assert [str(v) for v in find_unicode_table_violations(tmp_path)] == [
        (
            "src/provsnap/_core/seq.py:2: unicode-table-method: calls upper(),"
            " which reads the Unicode database"
        )
    ]


@pytest.mark.parametrize(
    "source",
    [
        r"code: str = Field(pattern=r'^\w+$')",
        r"code = Annotated[str, StringConstraints(pattern=r'^\d{4}$')]",
        r"code = constr(pattern=r'\s')",
        r"code = Field(pattern=r'^[a-z]+\b')",
        r"code = Field(pattern=r'\W\D\S\B')",
        r"code = Field(pattern=r'\p{L}')",
        r"code = Field(pattern=r'(?i)^pdb$')",
        r"code = Field(pattern=r'^(?i:pdb)$')",
        r"code = Field(pattern=ID_PATTERN)",
        r"found = pc.match_substring_regex(values, pattern=r'\d')",
    ],
)
def test_a_unicode_class_in_a_library_pattern_fails(
    tmp_path: Path, source: str
) -> None:
    """Patterns for pydantic and pyarrow may not match by Unicode class or case.

    `ID_PATTERN` is a module constant, which the guard reads like a literal.
    """
    module = f"ID_PATTERN = r'^\\w+$'\n{source}"
    rules = _rules(tmp_path, module)
    assert "3:unicode-pattern-class" in rules


@pytest.mark.parametrize(
    "source",
    [
        "code = Field(pattern=r'^[A-Za-z0-9_]+$')",
        "code = Field(pattern=r'^[0-9]{4}$')",
        r"code = Field(pattern=r'^\\w$')",
        r"code = Field(pattern=r'^\.json$')",
        "code = Field(pattern=r'^(?P<id>[0-9]+)$')",
        "code = Field(pattern=ASCII_ID)",
        r"code = Field(pattern=rb'\w')",
    ],
)
def test_an_ascii_library_pattern_passes(tmp_path: Path, source: str) -> None:
    r"""ASCII classes, an escaped backslash, and named groups pass."""
    module = f"ASCII_ID = '^[0-9]+$'\n{source}"
    assert _rules(tmp_path, module) == []


@pytest.mark.parametrize(
    "source",
    [
        "code = Field(pattern=make_pattern())",
        "code = Field(pattern=f'^{PREFIX}$')",
        "code = Field(pattern=TWICE)",
    ],
)
def test_a_library_pattern_the_guard_cannot_read_fails(
    tmp_path: Path, source: str
) -> None:
    """A computed pattern, or a name assigned twice, cannot be checked."""
    module = f"TWICE = 'a'\nTWICE = 'b'\n{source}"
    assert _rules(tmp_path, module) == ["4:unicode-pattern-class"]


@pytest.mark.parametrize(
    "source",
    [
        "code = StringConstraints(to_upper=True)",
        "code = constr(to_lower=True)",
        "code = StringConstraints(strip_whitespace=True)",
        "config = ConfigDict(str_to_upper=True)",
        "config = ConfigDict(str_to_lower=FLAG)",
        "config = ConfigDict(str_strip_whitespace=True)",
        "config = {'str_to_lower': True}",
        "class Model(BaseModel, str_strip_whitespace=True):\n    pass",
    ],
)
def test_a_case_or_whitespace_transform_fails(tmp_path: Path, source: str) -> None:
    """The case and whitespace transforms of pydantic use the Unicode database."""
    assert _rules(tmp_path, source) == ["2:unicode-string-transform"]


@pytest.mark.parametrize(
    "source",
    [
        "code = StringConstraints(to_upper=False, max_length=4)",
        "config = ConfigDict(str_strip_whitespace=None, frozen=True)",
        "config = {'str_to_lower': False, 'strict': True}",
    ],
)
def test_a_transform_that_is_off_passes(tmp_path: Path, source: str) -> None:
    """A transform explicitly set to `False` or `None` passes."""
    assert _rules(tmp_path, source) == []


@pytest.mark.parametrize(
    "source",
    [
        "when = datetime.strptime(text, '%Y')",
        "when = datetime.datetime.strptime(text, '%Y-%m-%d')",
        "parse = date_type.strptime",
        "from time import strptime as parse_time\nwhen = parse_time(text, '%Y')",
        "when = pc.strptime(values, format='%Y', unit='s')",
    ],
)
def test_strptime_fails(tmp_path: Path, source: str) -> None:
    """`strptime` accepts non-ASCII digits, so every route to it fails."""
    rules = _rules(tmp_path, source)
    assert rules
    assert set(rules) == {f"{1 + len(source.splitlines())}:unicode-strptime"}


@pytest.mark.parametrize(
    "source",
    [
        "upper = pc.utf8_upper(values)",
        "lengths = pyarrow.compute.utf8_length(values)",
        "trimmed = pc.utf8_trim_whitespace(values)",
        "normal = pc.utf8_normalize(values, form='NFC')",
        "found = pc.match_substring_regex(values, 'abc')",
        "parts = pc.split_pattern_regex(values, ',')",
        "upper = pc.call_function('utf8_upper', [values])",
        "found = pc.match_substring(values, 'abc', ignore_case=True)",
    ],
)
def test_a_unicode_arrow_kernel_fails(tmp_path: Path, source: str) -> None:
    """The `utf8` and regex kernels of pyarrow, and its case folding, fail."""
    assert _rules(tmp_path, source) == ["2:unicode-arrow-kernel"]


@pytest.mark.parametrize(
    "source",
    [
        "upper = pc.ascii_upper(values)",
        "found = pc.match_substring(values, 'abc')",
        "found = pc.match_substring(values, 'abc', ignore_case=False)",
        "lengths = pc.binary_length(values)",
        "parts = pc.split_pattern(values, ',')",
    ],
)
def test_an_ascii_arrow_kernel_passes(tmp_path: Path, source: str) -> None:
    """ASCII and binary kernels, and literal matching, pass."""
    assert _rules(tmp_path, source) == []


def test_the_library_rules_apply_only_to_the_core(tmp_path: Path) -> None:
    """Adapters may validate and parse with Unicode-aware libraries."""
    source = (
        "code = Field(pattern=r'\\w')\nx = pc.utf8_upper(v)\n"
        "when = datetime.strptime(t, '%Y')\nc = ConfigDict(str_to_upper=True)"
    )
    assert _rules(tmp_path, source, module="sources/pubchem.py") == []


@pytest.mark.parametrize(
    "source",
    [
        "from pydantic import HttpUrl",
        "from pydantic import AnyUrl, EmailStr",
        "from pydantic import NameEmail as Email",
        "from pydantic.networks import PostgresDsn",
        "from pydantic_core import Url",
        "from pydantic_core import MultiHostUrl",
        "import pydantic\nurl: pydantic.HttpUrl",
        "import pydantic as p\nkind = p.AnyHttpUrl",
    ],
)
def test_a_pydantic_url_or_email_type_fails(tmp_path: Path, source: str) -> None:
    """URL and email types normalize hosts with version-dependent IDNA tables."""
    line = 1 + len(source.splitlines())
    assert set(_rules(tmp_path, source)) == {f"{line}:unicode-url-type"}


@pytest.mark.parametrize(
    "source",
    [
        "from pydantic import BaseModel, Field, StringConstraints",
        "from pydantic import UrlConstraints",
        "from yarl import URL",
        "url: str = Field(pattern=r'^https://[a-z0-9.-]+/[!-~]*$')",
    ],
)
def test_other_pydantic_names_and_plain_str_urls_pass(
    tmp_path: Path, source: str
) -> None:
    """A URL held as a `str` with an ASCII grammar passes."""
    assert _rules(tmp_path, source) == []


@pytest.mark.parametrize(
    ("source", "rule"),
    [
        ("code = StringConstraints(True, True)", "unicode-string-transform"),
        ("code = StringConstraints(None, None, True)", "unicode-string-transform"),
        (
            r"code = StringConstraints(None, None, None, None, None, None, r'\w')",
            "unicode-pattern-class",
        ),
        ("code = StringConstraints(*options)", "unicode-string-transform"),
    ],
)
def test_positional_string_constraints_are_read(
    tmp_path: Path, source: str, rule: str
) -> None:
    """`StringConstraints(True, True)` strips and uppercases, so it fails."""
    assert set(_rules(tmp_path, source)) == {f"2:{rule}"}


def test_positional_string_constraints_that_are_off_pass(tmp_path: Path) -> None:
    """Positional transforms set to `False` or `None` pass."""
    source = "code = StringConstraints(False, None, False, True, 1, 4)"
    assert _rules(tmp_path, source) == []


@pytest.mark.parametrize("boundary", [r"\<", r"\>"])
def test_rust_word_boundaries_fail(tmp_path: Path, boundary: str) -> None:
    r"""Rust's regex treats `\<` and `\>` as Unicode word boundaries."""
    source = f"code = Field(pattern=r'{boundary}pdb')"
    assert _rules(tmp_path, source) == ["2:unicode-pattern-class"]


@pytest.mark.parametrize(
    "source",
    [
        "def make(ID):\n    return Field(pattern=ID)",
        "def make():\n    ID = r'\\w'\n    return Field(pattern=ID)",
        "def make():\n    for ID in PATTERNS:\n        return Field(pattern=ID)",
        "def make():\n    global ID\n    ID = r'\\w'",
    ],
)
def test_a_constant_rebound_anywhere_is_not_trusted(
    tmp_path: Path, source: str
) -> None:
    """A name that a function binds is not the module constant it shadows."""
    module = f"ID = '^[0-9]+$'\ncode = Field(pattern=ID)\n{source}"
    assert "3:unicode-pattern-class" in _rules(tmp_path, module)
