# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Self-tests for the citation guard in `tests/_guards/citations.py`.

The guard reads this file too, so each text that breaks a rule is joined from
pieces at run time, and each title is checked against the small specification
below rather than the real one.
"""

import shutil
import subprocess
from pathlib import Path, PurePosixPath

import pytest

from _guards.citations import (
    ADR,
    SECTION_SIGN,
    SPEC_NUMBER,
    SPEC_TITLE,
    TEST_NAME,
    Heading,
    Problem,
    find_citation_violations,
    find_problems,
    find_test_name_problems,
    markdown_prose,
    python_prose,
    read_headings,
    resolve_title,
)
from _guards.synthetic import write_tree

_SIGN = "\N{SECTION SIGN}"
_SPEC = "lock " + "specification"
_IN = " in the " + _SPEC
_PATH = "docs/spec/" + "lock-v1.md"

_SPECIFICATION = """\
# An Example Specification: Normative

## 1. Scope

### 1.1 The Window

## 2. Artifacts

### 2.1 `select`

## 3. The Lock Document

### 3.1 Artifacts

### 3.2 Options ##

## 4. Recipe Normalization

### 4.1 Options

#### 4.1.1 A Detail

~~~text
# 5. Not a Heading
~~~

## Appendix C. Example Locks (Informative)

### C.1 Format
"""

_HEADINGS = read_headings(_SPECIFICATION)
_ADRS = frozenset({"0024"})


def _cite(*titles: str) -> str:
    """Cite titles of the example specification, joined as a list."""
    quoted = [f'"{title}"' for title in titles]
    if len(quoted) > 1:
        quoted[-1] = "and " + quoted[-1]
    return "See " + ", ".join(quoted) + _IN + ".\n"


def _problems(text: str) -> list[tuple[int, str]]:
    return [
        (problem.line, problem.rule)
        for problem in find_problems(text, _HEADINGS, _ADRS)
    ]


def test_headings_lose_their_numbers_and_know_their_parents() -> None:
    """A heading's number goes, and its parent is the nearest one above it."""
    assert read_headings(_SPECIFICATION) == [
        Heading(1, "An Example Specification: Normative", None),
        Heading(2, "Scope", "An Example Specification: Normative"),
        Heading(3, "The Window", "Scope"),
        Heading(2, "Artifacts", "An Example Specification: Normative"),
        Heading(3, "`select`", "Artifacts"),
        Heading(2, "The Lock Document", "An Example Specification: Normative"),
        Heading(3, "Artifacts", "The Lock Document"),
        Heading(3, "Options", "The Lock Document"),
        Heading(2, "Recipe Normalization", "An Example Specification: Normative"),
        Heading(3, "Options", "Recipe Normalization"),
        Heading(4, "A Detail", "Options"),
        Heading(
            2, "Example Locks (Informative)", "An Example Specification: Normative"
        ),
        Heading(3, "Format", "Example Locks (Informative)"),
    ]


@pytest.mark.parametrize(
    "title",
    [
        "The Window",
        "Artifacts",
        "The Lock Document: Artifacts",
        "Recipe Normalization: Options",
        "`select`",
        "Example Locks (Informative)",
        "An Example Specification: Normative",
        "Scope: The Window",
        "Options: A Detail",
    ],
)
def test_a_title_that_names_one_heading_resolves(title: str) -> None:
    """A bare title names the shallowest heading, and a parent picks a deeper one."""
    assert resolve_title(title, _HEADINGS) is None


@pytest.mark.parametrize(
    ("title", "reason"),
    [
        ("Options", "more than one heading at the same level"),
        ("The Lock Document: Options: A Detail", "not the title of a heading"),
        ("Scope: Artifacts", "not the title of a heading"),
        ("Not a Heading", "not the title of a heading"),
        ("the window", "not the title of a heading"),
        ("4.1 Options", "not the title of a heading"),
    ],
)
def test_a_title_that_names_no_single_heading_fails(title: str, reason: str) -> None:
    """A title that two headings share at one level, or that none has, fails."""
    message = resolve_title(title, _HEADINGS)
    assert message is not None
    assert reason in message


def test_a_parent_that_two_headings_share_is_ambiguous() -> None:
    """A parent and title that two headings share name neither of them."""
    headings = [
        Heading(2, "Part", None),
        Heading(3, "Item", "Part"),
        Heading(2, "Part", None),
        Heading(3, "Item", "Part"),
    ]
    message = resolve_title("Part: Item", headings)
    assert message is not None
    assert "more than one heading" in message


@pytest.mark.parametrize(
    "text",
    [
        _cite("The Window"),
        _cite("Artifacts", "The Lock Document: Artifacts", "`select`"),
        _cite("Example Locks (Informative)"),
        '"Scope" and "The Window"' + _IN + " (`docs/spec/lock-v1.md`).\n",
        '"Scope", "Artifacts", or\n"The Window"' + _IN + "'s rules.\n",
        'See "The\n    Window"\n    in the lock\n    ' + "specification.\n",
        "We follow RFC 8785 section 3.2.2 and RFC 6962 section 2.1.\n",
        "The " + _SPEC + " takes RFC 3339 section 5.6 and JSON Schema Validation"
        " section 6.1.1 as they are.\n",
        "The vectors `num-float-1.0`, `mth-ct-8`, and `selection-pubchem-default`.\n",
        "The reasons are in ADR 0024, Selection Recorded in the Lock.\n",
        "The " + _SPEC + " (`docs/spec/lock-v1.md`) and ADR 0024.\n",
        "Two rules of the " + _SPEC + ": A lock is UTF-8, and rule 2 is ours.\n",
        "The lock-v1 vectors, in `lock-v1-vectors.json`, pin 1.5 million rows.\n",
        'A "quoted" word, then "The Window"' + _IN + ".\n",
        '"Scope". Then "The Window"' + _IN + ".\n",
        '"The Window" in `' + _PATH + "` and in " + _PATH + ".\n",
        (
            "`docs/spec/lock-v1.schema.json` section 2 and `lock-v1-vectors.json`"
            " entry 3.\n"
        ),
    ],
)
def test_good_citations_pass(text: str) -> None:
    """Titles, external standards' numbers, vector IDs, and ADRs all pass."""
    assert _problems(text) == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f"See {_SIGN}9.5 and {_SIGN}{_SIGN}2-3.\n", [(1, SECTION_SIGN)]),
        ("A\nB " + "lock-v1" + " rule 3.\n", [(2, SPEC_NUMBER)]),
        ("lock-v1" + ", rules 1 to 3 and 5\n", [(1, SPEC_NUMBER)]),
        ("lock-v1" + "'s entry 108\n", [(1, SPEC_NUMBER)]),
        ("lock-v1" + " 11.4\n", [(1, SPEC_NUMBER)]),
        ("lock-v1" + " restriction 3\n", [(1, SPEC_NUMBER)]),
        ("section 9.5 of `" + _PATH + "`\n", [(1, SPEC_NUMBER)]),
        ("`" + _PATH + "`" + " section 9.5\n", [(1, SPEC_NUMBER)]),
        ("section 9.5 of " + _PATH + "\n", [(1, SPEC_NUMBER)]),
        ("[section 9.5](" + "../" + _PATH + "#the-window)\n", [(1, SPEC_NUMBER)]),
        ('"Nope" in `' + _PATH + "`.\n", [(1, SPEC_TITLE)]),
        ('"Nope" (as stated) and "The Window"' + _IN + ".\n", [(1, SPEC_TITLE)]),
        ('"The Window" (rule 2)' + _IN + ".\n", [(1, SPEC_NUMBER)]),
        ('"The Window" (rules 1 and 4) and\n"Scope"' + _IN + ".\n", [(1, SPEC_NUMBER)]),
        ("lock-v1" + " Appendix C\n", [(1, SPEC_NUMBER)]),
        ("The " + _SPEC + " (`docs/spec/x.md`), step (a)\n", [(1, SPEC_NUMBER)]),
        ("section 11.4 of the\n" + _SPEC + "\n", [(1, SPEC_NUMBER)]),
        ("rules 7, 9, and 10 in " + "lock-v1" + "\n", [(1, SPEC_NUMBER)]),
        ("11.4 of " + "lock-v1" + "\n", [(1, SPEC_NUMBER)]),
        ("See " + "lock-v1.md" + "#95-the-window.\n", [(1, SPEC_NUMBER)]),
        ("See " + "lock-v1.md" + "#appendix-c-x.\n", [(1, SPEC_NUMBER)]),
        ('rule 3 of "The Window"' + _IN, [(1, SPEC_NUMBER)]),
        (_cite("Options"), [(1, SPEC_TITLE)]),
        (_cite("No Such Title"), [(1, SPEC_TITLE)]),
        ("x\n" + _cite("The Window", "Nope"), [(2, SPEC_TITLE)]),
        ('"Scope",\n"Nope",\nand "The Window"' + _IN + ".\n", [(2, SPEC_TITLE)]),
        ('"Nope" and "The Window"' + _IN + " (`docs/x.md`).\n", [(1, SPEC_TITLE)]),
        (
            '"Scope", "No", and "Nope"' + _IN + ".\n",
            [(1, SPEC_TITLE), (1, SPEC_TITLE)],
        ),
        ('One "Bad\n Title"' + _IN + ".\n", [(1, SPEC_TITLE)]),
        ("ADR " + "9999\n", [(1, ADR)]),
        ("ADR " + "24\n", [(1, ADR)]),
        ("ADRs 0024 and\n" + "9999\n", [(2, ADR)]),
    ],
)
def test_bad_citations_fail_on_their_line(
    text: str, expected: list[tuple[int, str]]
) -> None:
    """Each bad citation is reported once, at the line where it starts."""
    assert _problems(text) == expected


def test_problems_say_what_is_wrong() -> None:
    """A message names the bad title, even in a list, or the missing record."""
    text = _cite("Scope", "Nope", "The Window") + "ADR " + "9999\n"
    problems = find_problems(text, _HEADINGS, _ADRS)
    assert problems == [
        Problem(
            1,
            SPEC_TITLE,
            '"Nope" is not the title of a heading of ' + "docs/spec/lock-v1.md",
        ),
        Problem(2, ADR, "ADR " + "9999 has no file docs/adr/9999-*.md"),
    ]


def test_python_prose_keeps_comments_and_strings_in_place() -> None:
    """Code becomes a mark, and comments and strings keep their offsets."""
    source = 'x = f("a\\"b", 2)  # c\ny = f"d{x}e"\n'
    prose = python_prose(source)
    assert len(prose) == len(source)
    assert prose.split("\n") == [
        '\0 \0 \0\0 a "b \0 \0\0    c',
        "\0 \0   d\0\0\0e ",
        "",
    ]


def test_a_title_wrapped_over_comment_lines_is_joined() -> None:
    """A title that wraps over comments, or adjacent literals, reads as one."""
    good = (
        '# See "The\n# Window"' + _IN + ".\n"
        "x = (\n    '\"The '\n    'Window\"" + _IN + "'\n)\n"
    )
    assert _problems(python_prose(good)) == []
    bad = 'x = 1\n# See "The\n# Door"' + _IN + ".\n"
    assert _problems(python_prose(bad)) == [(2, SPEC_TITLE)]


def test_code_between_strings_ends_a_citation() -> None:
    """A title and the name of the specification in separate literals stay apart."""
    source = "f('\"Nope\"', 'in the " + _SPEC + "')\n"
    assert _problems(python_prose(source)) == []


def test_a_file_that_does_not_tokenize_is_read_whole() -> None:
    """A file that is not Python is checked as it is."""
    source = f'x = """\n{_SIGN}\n'
    assert _problems(python_prose(source)) == [(2, SECTION_SIGN)]


def test_a_spec_number_message_quotes_what_it_matched() -> None:
    """A `spec-number` message shows the text it matched, its whitespace joined."""
    problems = find_problems("lock-v1" + "\n  rule 3.\n", _HEADINGS, _ADRS)
    assert len(problems) == 1
    assert problems[0].message.endswith(": 'lock-v1" + " rule 3'")


def test_escaped_quotes_in_a_python_string_read_as_quotes() -> None:
    """A title between escaped quotes is checked, in plain and formatted strings."""
    good = 'msg = "\\"The Window\\" in the ' + _SPEC + '"\n'
    bad = 'msg = "\\"Nope\\" in the ' + _SPEC + '"\n'
    numbered = 'msg = f"rule 3 of \\"The Window\\" in the ' + _SPEC + '"\n'
    code = 'msg = "see \\"`Nope`\\" in the ' + _SPEC + '"\n'
    escaped = 'msg = "\\"Nope\\"\\n in the ' + _SPEC + '"\n'
    assert _problems(python_prose(good)) == []
    assert _problems(python_prose(bad)) == [(1, SPEC_TITLE)]
    assert _problems(python_prose(numbered)) == [(1, SPEC_NUMBER)]
    assert _problems(python_prose(code)) == [(1, SPEC_TITLE)]
    assert _problems(python_prose(escaped)) == [(1, SPEC_TITLE)]


def test_only_a_leading_number_is_removed_from_a_heading() -> None:
    """A number inside a heading's title stays part of the title."""
    text = (
        "## 1. Scope\n\n### Added in Draft 10 and Later\n\n"
        "### Notes on A.1 Vectors\n\n### 2.3.1 Using SHA 256 Digests\n"
    )
    assert [heading.title for heading in read_headings(text)] == [
        "Scope",
        "Added in Draft 10 and Later",
        "Notes on A.1 Vectors",
        "Using SHA 256 Digests",
    ]


def test_curly_quotes_read_as_straight_ones_in_markdown() -> None:
    """Curly quotes around a title, or before a possessive, are straightened."""
    left = "\N{LEFT DOUBLE QUOTATION MARK}"
    right = "\N{RIGHT DOUBLE QUOTATION MARK}"
    text = (
        "See " + left + "Nope" + right + _IN + ".\n"
        "lock-v1" + "\N{RIGHT SINGLE QUOTATION MARK}s section 9.5\n"
    )
    prose = markdown_prose(text)
    assert len(prose) == len(text)
    assert _problems(prose) == [(1, SPEC_TITLE), (2, SPEC_NUMBER)]


_TESTS = (
    "def test_the_defaults_of_section_11_4() -> None:\n"
    "    pass\n"
    "\n"
    "async def test_rule_7_holds() -> None:\n"
    "    pass\n"
    "\n"
    "def test_the_window() -> None:\n"
    "    pass\n"
)


def test_test_names_that_cite_a_number_are_found() -> None:
    """A test named after a numbered section or rule is reported on its line."""
    problems = find_test_name_problems(_TESTS)
    assert [(problem.line, problem.rule) for problem in problems] == [
        (1, TEST_NAME),
        (4, TEST_NAME),
    ]
    assert "test_rule_7_holds" in problems[1].message


def test_test_names_that_cite_an_external_standard_pass() -> None:
    """A test named after a section of an external standard keeps its number."""
    source = (
        "def test_rfc_8785_section_3_2_2_numbers() -> None:\n"
        "    pass\n"
        "def test_json_schema_validation_section_6_1_1() -> None:\n"
        "    pass\n"
    )
    assert find_test_name_problems(source) == []


@pytest.mark.parametrize(
    "name",
    [
        "test_rfc_8785_numbers_and_section_9_5",
        "test_the_lock_json_schema_follows_section_9_1",
        "test_iso_8601_dates_of_section_2_4",
        "test_rfc_8785_section_3_2_and_section_9_5",
    ],
)
def test_a_standard_exempts_only_the_number_right_after_it(name: str) -> None:
    """A standard named elsewhere in a test name does not exempt a cited number."""
    source = "def " + name + "() -> None:\n    pass\n"
    problems = find_test_name_problems(source)
    assert [(problem.line, problem.rule) for problem in problems] == [(1, TEST_NAME)]


def _repository(root: Path, tracked: dict[str, str]) -> None:
    """Write files into a new git repository, and add them all."""
    git = shutil.which("git")
    assert git is not None
    write_tree(root, tracked)
    for arguments in (["init", "--quiet"], ["add", "--", *tracked]):
        # git with fixed arguments, run on files the test wrote.
        subprocess.run(  # noqa: S603 - see the comment above
            [git, "-C", str(root), *arguments],
            check=True,
            capture_output=True,
            timeout=60,
        )


def test_only_tracked_files_under_src_and_tests_are_checked(tmp_path: Path) -> None:
    """Untracked files, other types, and files elsewhere are not read."""
    bad = f"{_SIGN}1\n"
    _repository(
        tmp_path,
        {
            "src/a.py": f"# {bad}",
            "src/b.toml": f"# {bad}",
            "tests/c.md": _cite("The Window") + "ADR " + "0001\n",
            "tests/d.toml": f"x = 1  # {bad}",
            "tests/e.txt": bad,
            "tests/test_f.py": _TESTS,
            "docs/g.md": bad,
            "h.py": f"# {bad}",
        },
    )
    write_tree(
        tmp_path,
        {
            "tests/untracked.py": f"# {bad}",
            "docs/spec/lock-v1.md": _SPECIFICATION,
            "docs/adr/0001-record-decisions.md": "# Record Decisions\n",
        },
    )
    expected = [
        (PurePosixPath("src/a.py"), 1, SECTION_SIGN),
        (PurePosixPath("src/b.toml"), 1, SECTION_SIGN),
        (PurePosixPath("tests/d.toml"), 1, SECTION_SIGN),
    ]
    violations = find_citation_violations(tmp_path)
    assert [(v.path, v.line, v.rule) for v in violations] == [
        *expected,
        (PurePosixPath("tests/test_f.py"), 1, TEST_NAME),
        (PurePosixPath("tests/test_f.py"), 4, TEST_NAME),
    ]


def test_without_a_specification_every_title_fails(tmp_path: Path) -> None:
    """A tree without the specification or the records resolves nothing."""
    _repository(tmp_path, {"tests/a.md": _cite("The Window") + "ADR " + "0024\n"})
    violations = find_citation_violations(tmp_path)
    assert [(v.line, v.rule) for v in violations] == [(1, SPEC_TITLE), (2, ADR)]
