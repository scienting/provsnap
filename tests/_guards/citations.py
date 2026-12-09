# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The citation guard: we cite the lock specification by section title.

A section number names neither the file nor the subject, and it goes wrong
without a sound when a draft renumbers the specification. So our docstrings,
comments, and messages cite a section of `docs/spec/lock-v1.md` by its
heading's title without the number, as in `"The Window" in the lock
specification`, and state a rule of the specification in words. A decision
record is cited by its four-digit number, as in `ADR 0024`.

The guard reads every Python and TOML file that git tracks under `src/` and
`tests/`, and every Markdown file it tracks under `tests/`. In a Python file
it reads only the comments and the string literals, docstrings included; it
reads the other files whole. Other files, such as JSON fixtures, hold data
and no prose of ours. It has four rules:

- `section-sign`: no line holds the section sign.
- `spec-number`: no section, rule, entry, step, or restriction number stands
  next to "lock-v1", the path of the specification, or "lock
  specification", before or after it, or in the text of a link to the
  specification.
- `spec-title`: each quoted title before "in the lock specification", or
  before "in" and the path of the specification, names one heading of the
  specification, and so does each title of a list before it. A bare title
  names the shallowest heading that has it, and fails when two headings at
  that level share it; a title written as `Parent: Title` names the heading
  with that title whose nearest enclosing heading has the parent's title. The
  headings are read from the specification at run time, and whitespace is
  joined across wrapped lines.
- `adr`: each `ADR NNNN` has four digits and a file `docs/adr/NNNN-*.md`.

A fifth rule, `test-name`, fails on the name of a test function that cites a
numbered section, rule, entry, or step, such as one that ends in `section_5_2`.
It reads code, not prose, and applies to every Python file the guard reads,
because the names of tests are in the scope of the convention too. Each
keyword and number in a name fails unless an external standard and its
number stand right before it, as in `rfc_8785_section_3`. A number without
its keyword, as in `of_9_5`, and an appendix letter are beyond what the rule
can tell from any other number in a name.

External standards keep their own section numbers, such as those of RFC
8785, and a vector ID is no number, so the guard flags a number only next to
the name of the lock specification. A rule number cited without that name,
as in a bare "rule 2", is beyond what syntax can tell from any other
numbered list, and so is "the specification" alone, which could name an
external standard.
"""

import bisect
import io
import re
import tokenize
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from _guards.syntax import Violation, sort_violations, tracked_files

SPEC = PurePosixPath("docs/spec/lock-v1.md")
"""The lock specification, whose headings a cited title must name."""

ADR_DIR = PurePosixPath("docs/adr")
"""The decision records, each a file `NNNN-title.md`."""

PATTERNS = ("src/*.py", "src/*.toml", "tests/*.py", "tests/*.toml", "tests/*.md")
"""The files the guard reads, as `git ls-files` pathspecs."""

SECTION_SIGN = "section-sign"
"""The rule against the section sign."""

SPEC_NUMBER = "spec-number"
"""The rule against a number that cites the lock specification."""

SPEC_TITLE = "spec-title"
"""The rule that a cited title names one heading of the specification."""

ADR = "adr"
"""The rule that a cited decision record exists."""

TEST_NAME = "test-name"
"""The rule against a test name that cites a numbered part of a document."""

_CODE = "\0"
"""What stands for code in a Python file's prose, so that no pattern crosses it."""

_QUOTES = str.maketrans(
    {
        "\N{LEFT DOUBLE QUOTATION MARK}": '"',
        "\N{RIGHT DOUBLE QUOTATION MARK}": '"',
        "\N{RIGHT SINGLE QUOTATION MARK}": "'",
    }
)
_CLOSING_NEIGHBORS = frozenset(".,;:!?)]}'\"\\")

_SPEC_PATH = r"(?<![\w./-])`?(?:[\w.-]+/)*(?i:lock-v1)(?:\.md)?(?![\w-]|\.\w)`?"
_SPEC_NAME = rf"(?:{_SPEC_PATH}|(?<![\w-])(?i:lock\s+specification)(?![\w-]))"
_KEYWORD = (
    r"(?i:sections?|rules?|entry|entries|steps?|restrictions?|appendix"
    r"|appendices|paragraphs?|clauses?)"
)
_NUMBER = r"(?:(?:\d+(?:\.\d+)*[a-z]?|[A-G](?:\.\d+)*)\b|\([a-z0-9]{1,3}\))"
_DOTTED = r"\d+(?:\.\d+)+\b"
_NUMBERS = (
    rf"{_NUMBER}(?:(?:\s*,\s*(?:(?:and|or)\s+)?|\s+(?:and|or|to|through)\s+|\s*-\s*)"
    rf"{_NUMBER})*"
)
_TITLE = r'"(?=[^\s"])[^"\0]*(?<=[^\s"])"'
_ASIDE = r'(?:\s*\([^()"\0]*\))?'
_IN_SPEC = rf"\s+in\s+(?:the\s+lock\s+specification(?![\w-])|{_SPEC_PATH})"

_SPEC_NUMBERS = re.compile(
    "|".join(
        (
            # The name, then a numbered section, rule, entry, or step, or a
            # dotted section number alone.
            (
                rf"{_SPEC_NAME}(?:'s)?(?:\s*\([^()\0]*\))?\s*[,:]?\s+"
                rf"(?:{_KEYWORD}\s+{_NUMBERS}|{_DOTTED})"
            ),
            # A numbered section, rule, entry, or step, then the name.
            rf"{_KEYWORD}\s+{_NUMBERS}\s+(?:of|in)\s+(?:the\s+)?{_SPEC_NAME}",
            rf"\b{_DOTTED}\s+(?:of|in)\s+(?:the\s+)?{_SPEC_NAME}",
            # A numbered rule of a section cited by its title.
            rf"{_KEYWORD}\s+{_NUMBERS}\s+(?:of|in)\s+{_TITLE}{_IN_SPEC}",
            # A numbered section in the text of a link to the specification.
            rf"{_KEYWORD}\s+{_NUMBERS}[^\[\]\0]*\]\(\s*{_SPEC_PATH}",
            # A link to a numbered heading, whose anchor starts with its number.
            r"(?<![\w-])(?i:lock-v1)\.md#(?:\d|appendix-)",
        )
    )
)
_TITLE_LIST = re.compile(
    rf"(?:{_TITLE}{_ASIDE}(?:\s*,\s*(?:(?:and|or)\s+)?|\s+(?:and|or)\s+))*"
    rf"{_TITLE}{_ASIDE}{_IN_SPEC}"
)
_NUMBERED_ASIDE = re.compile(
    rf'{_TITLE}\s*(\([^()"\0]*\b{_KEYWORD}\s+{_NUMBERS}[^()"\0]*\))'
)
_TEST_DEFINITION = re.compile(
    r"^[ \t]*(?:async[ \t]+)?def[ \t]+(test_\w*)", re.MULTILINE
)
_NAME_NUMBER = re.compile(r"_(?:section|rule|entry|step|restriction|appendix)s?_\d")
_STANDARD_BEFORE = re.compile(
    r"_(?:(?:rfc|pep|iso|fips|ecma)_?\d+|json_schema(?:_validation)?)\Z"
)
_QUOTED = re.compile(r'"((?=[^\s"])[^"\0]*(?<=[^\s"]))"')
_ADRS = re.compile(
    r"\bADRs?\s+(\d+(?:(?:\s*,\s*(?:(?:and|or)\s+)?|\s+(?:and|or|to)\s+)\d+)*)\b"
)
_DIGITS = re.compile(r"\d+")
_HEADING = re.compile(r"(#{1,6})[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*")
_NUMBERING = re.compile(r"(?:Appendix [A-Z]\.|[A-Z](?:\.\d+)+|\d+(?:\.\d+)*\.?)[ \t]+")
_FENCE = re.compile(r"[ \t]*(`{3,}|~{3,})")
_PROSE_TOKENS = frozenset(
    {
        tokenize.COMMENT,
        tokenize.STRING,
        tokenize.FSTRING_START,
        tokenize.FSTRING_MIDDLE,
        tokenize.FSTRING_END,
    }
)
_STRING_START = re.compile(r"[A-Za-z]*('''|\"\"\"|'|\")")


@dataclass(frozen=True, slots=True)
class Heading:
    """One heading of the lock specification.

    Attributes:
        level: The number of `#` marks, from 1 to 6.
        title: The heading's text without its number, such as `The Window`.
        parent: The title of the nearest heading above it with a smaller
            level, or `None` for a heading that has none.
    """

    level: int
    title: str
    parent: str | None


@dataclass(frozen=True, slots=True)
class Problem:
    """One bad citation in a file's text.

    Attributes:
        line: The 1-based line where the citation starts.
        rule: The short name of the rule it breaks.
        message: What is wrong, and how to fix it.
    """

    line: int
    rule: str
    message: str


def read_headings(text: str) -> list[Heading]:
    """Read the headings of a Markdown document, numbers removed.

    Fenced code is skipped, so a comment line in an example is no heading.

    Args:
        text: The Markdown text of the specification.

    Returns:
        Each heading, in document order.
    """
    headings: list[Heading] = []
    above: list[Heading] = []
    fence: str | None = None
    for line in text.split("\n"):
        match = _FENCE.match(line)
        marker = str(match[1]) if match else ""
        if fence is not None:
            if marker[:1] == fence[0] and len(marker) >= len(fence):
                fence = None
            continue
        if marker:
            fence = marker
            continue
        heading = _HEADING.fullmatch(line)
        if heading is None:
            continue
        level = len(heading[1])
        numbering = _NUMBERING.match(heading[2])
        title = _join(heading[2][numbering.end() :] if numbering else heading[2])
        while above and above[-1].level >= level:
            above.pop()
        parsed = Heading(level, title, above[-1].title if above else None)
        above.append(parsed)
        headings.append(parsed)
    return headings


def resolve_title(title: str, headings: Sequence[Heading]) -> str | None:
    """Tell why a cited title names no single heading.

    Args:
        title: The cited title, its whitespace joined.
        headings: The headings of the specification.

    Returns:
        `None` when the title names exactly one heading, and otherwise the
        reason it does not.
    """
    bare = [heading for heading in headings if heading.title == title]
    if bare:
        shallowest = min(heading.level for heading in bare)
        if sum(heading.level == shallowest for heading in bare) == 1:
            return None
        return (
            f'"{title}" is the title of more than one heading at the same '
            "level; write the parent's title before it, as Parent: Title"
        )
    nested = [
        heading
        for heading in headings
        for split in _colon_splits(title)
        if (heading.parent, heading.title) == split
    ]
    if len(nested) == 1:
        return None
    if nested:
        return f'"{title}" names more than one heading of {SPEC}'
    return f'"{title}" is not the title of a heading of {SPEC}'


def python_prose(text: str) -> str:
    """Keep only the comments and string literals of Python source.

    The result has the length and the line breaks of the source, so an offset
    in one is an offset in the other. Whitespace stays, so that prose wrapped
    over several comment lines or adjacent string literals reads as one run,
    and code becomes a mark that no pattern crosses. A comment's `#` and a
    string's prefix and quotes become spaces. So does the backslash of each
    escape, and an escaped quote moves to the side of its backslash that
    faces the text it quotes, so that it reads as an opening or a closing
    quote. Curly double quotes read as straight ones.

    Args:
        text: The source of a Python file.

    Returns:
        The prose, in place. A file that does not tokenize is returned whole.
    """
    starts = [0]
    for line in text.split("\n")[:-1]:
        starts.append(starts[-1] + len(line) + 1)
    chars = [char if char.isspace() else _CODE for char in text]
    try:
        for token in tokenize.generate_tokens(io.StringIO(text).readline):
            if token.type not in _PROSE_TOKENS:
                continue
            start = starts[token.start[0] - 1] + token.start[1]
            end = starts[token.end[0] - 1] + token.end[1]
            if token.type == tokenize.COMMENT:
                chars[start + 1 : end] = text[start + 1 : end]
                chars[start] = " "
            elif token.type == tokenize.FSTRING_MIDDLE and start <= end:
                chars[start:end] = _unescape(text[start:end])
            elif token.type in {tokenize.STRING, tokenize.FSTRING_START}:
                _keep_string(chars, text, start, end, token.type)
            elif token.type == tokenize.FSTRING_END:
                chars[start:end] = " " * (end - start)
    except (tokenize.TokenError, SyntaxError):
        return text.translate(_QUOTES)
    return "".join(chars).translate(_QUOTES)


def markdown_prose(text: str) -> str:
    """Read a Markdown or TOML file as prose, with curly quotes made straight.

    Args:
        text: The text of the file.

    Returns:
        The text, of the same length.
    """
    return text.translate(_QUOTES)


def find_problems(
    prose: str, headings: Sequence[Heading], adrs: Collection[str]
) -> list[Problem]:
    """Find the bad citations in a file's prose.

    Args:
        prose: The text to check: a Markdown file, or `python_prose` of a
            Python file.
        headings: The headings of the specification.
        adrs: The four-digit numbers of the decision records.

    Returns:
        Each problem once, in order of line.
    """
    starts = [0]
    starts.extend(index + 1 for index, char in enumerate(prose) if char == "\n")

    def line_of(offset: int) -> int:
        return bisect.bisect_right(starts, offset)

    problems = {
        Problem(
            number,
            SECTION_SIGN,
            "cite a section of the lock specification by its title, not by "
            "the section sign",
        )
        for number, line in enumerate(prose.split("\n"), start=1)
        if "\N{SECTION SIGN}" in line
    }
    problems.update(
        Problem(
            line_of(match.start()),
            SPEC_NUMBER,
            "cite the lock specification by section title, and state its "
            f"rules in words, not by number: {_join(match[0])!r}",
        )
        for match in _SPEC_NUMBERS.finditer(prose)
    )
    for match in _TITLE_LIST.finditer(prose):
        for quoted in _QUOTED.finditer(prose, match.start(), match.end()):
            reason = resolve_title(_join(quoted[1]), headings)
            if reason is not None:
                problems.add(Problem(line_of(quoted.start()), SPEC_TITLE, reason))
        for aside in _NUMBERED_ASIDE.finditer(prose, match.start(), match.end()):
            problems.add(
                Problem(
                    line_of(aside.start(1)),
                    SPEC_NUMBER,
                    "cite the lock specification by section title, and state its "
                    f"rules in words, not by number: {_join(aside[1])!r}",
                )
            )
    for match in _ADRS.finditer(prose):
        for digits in _DIGITS.finditer(prose, match.start(1), match.end(1)):
            reason = _adr_problem(digits[0], adrs)
            if reason is not None:
                problems.add(Problem(line_of(digits.start()), ADR, reason))
    return sorted(problems, key=lambda problem: (problem.line, problem.rule))


def find_test_name_problems(text: str) -> list[Problem]:
    """Find the test functions whose names cite a numbered part of a document.

    Args:
        text: The source of a Python file.

    Returns:
        One problem for each such name, in order of line.
    """
    return [
        Problem(
            text.count("\n", 0, match.start(1)) + 1,
            TEST_NAME,
            f"name {match[1]} by the subject it tests, not by a section number",
        )
        for match in _TEST_DEFINITION.finditer(text)
        if any(
            not _STANDARD_BEFORE.search(match[1], 0, number.start())
            for number in _NAME_NUMBER.finditer(match[1])
        )
    ]


def find_citation_violations(root: Path) -> list[Violation]:
    """Check the citations in every tracked file that the guard reads.

    Args:
        root: The root of the git work tree.

    Returns:
        One violation for each bad citation, sorted.
    """
    spec = root / SPEC
    headings = read_headings(spec.read_text(encoding="utf-8")) if spec.is_file() else []
    adr_dir = root / ADR_DIR
    adrs = (
        {path.name[:4] for path in adr_dir.glob("[0-9][0-9][0-9][0-9]-*.md")}
        if adr_dir.is_dir()
        else set()
    )
    violations: list[Violation] = []
    for path in tracked_files(root, PATTERNS):
        text = (root / path).read_text(encoding="utf-8")
        python = path.suffix == ".py"
        problems = find_problems(
            python_prose(text) if python else markdown_prose(text), headings, adrs
        )
        if python:
            problems.extend(find_test_name_problems(text))
        violations.extend(
            Violation(path, problem.line, problem.rule, problem.message)
            for problem in problems
        )
    return sort_violations(violations)


def _join(text: str) -> str:
    return " ".join(text.split())


def _colon_splits(title: str) -> list[tuple[str, str]]:
    return [
        (title[: match.start()], title[match.end() :])
        for match in re.finditer(": ", title)
    ]


def _adr_problem(number: str, adrs: Collection[str]) -> str | None:
    if len(number) != len("0000"):
        return f"write the number of ADR {number} with four digits"
    if number not in adrs:
        return f"ADR {number} has no file {ADR_DIR}/{number}-*.md"
    return None


def _keep_string(chars: list[str], text: str, start: int, end: int, kind: int) -> None:
    """Keep the body of a string literal, or the start of a formatted one, in place."""
    opening = _STRING_START.match(text, start, end)
    if opening is None:
        return
    body_start = opening.end()
    body_end = end if kind == tokenize.FSTRING_START else end - len(opening[1])
    chars[start:body_start] = " " * (body_start - start)
    chars[body_start:body_end] = _unescape(text[body_start:body_end])
    chars[body_end:end] = " " * (end - body_end)


def _unescape(body: str) -> str:
    """Blank the escapes of a string literal's body, keeping its length.

    An escaped quote is a closing quote when the end of the body, whitespace,
    punctuation, or another escape follows it, and an opening quote
    otherwise, as before a backtick. An escaped backslash, linefeed, tab, or
    carriage return reads as whitespace.
    """
    kept: list[str] = []
    index = 0
    while index < len(body):
        if body[index] != "\\" or index + 1 == len(body):
            kept.append(body[index])
            index += 1
            continue
        escaped = body[index + 1]
        after = body[index + 2 : index + 3]
        if escaped in "\"'":
            closing = not after or after.isspace() or after in _CLOSING_NEIGHBORS
            kept.extend((escaped, " ") if closing else (" ", escaped))
        else:
            kept.extend((" ", " " if escaped in "\\ntr" else escaped))
        index += 2
    return "".join(kept)
