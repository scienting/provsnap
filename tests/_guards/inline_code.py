# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""The inline-code guard: inline code takes single backticks.

The docs and the docstrings are Markdown, which marks inline code with one
backtick on each side. Two on each side is the mark of reStructuredText, and
Markdown needs it only for a span that holds a backtick itself.

Rule `double-backtick`, checked over every Python and Markdown file that git
tracks: no line opens and closes a span with exactly two backticks unless the
span holds a backtick. Fenced code in a Markdown file is skipped. A Python file
is read whole, so its comments, docstrings, and string literals are all
checked.
"""

import re
from pathlib import Path

from _guards.syntax import Violation, sort_violations, tracked_files

RULE = "double-backtick"
"""The name of the rule this guard checks."""

PATTERNS = ("*.md", "*.py")
"""The files the guard reads, as `git ls-files` pathspecs."""

_DOUBLE = re.compile(r"(?<!`)`{2}(?!`)[^`\n]+?(?<!`)`{2}(?!`)")
_FENCE = re.compile(r"[ \t]*(`{3,}|~{3,})")


def find_double_backticks(text: str, *, markdown: bool) -> list[int]:
    """Find the lines that hold a double-backtick span without a backtick in it.

    Args:
        text: The file's text.
        markdown: Whether the text is Markdown, whose fenced code is skipped.

    Returns:
        The 1-based number of each such line, in order.
    """
    found: list[int] = []
    fence: str | None = None
    for number, line in enumerate(text.split("\n"), start=1):
        match = _FENCE.match(line) if markdown else None
        marker = str(match[1]) if match else ""
        if fence is not None:
            if marker[:1] == fence[0] and len(marker) >= len(fence):
                fence = None
        elif marker:
            fence = marker
        elif _DOUBLE.search(line):
            found.append(number)
    return found


def find_inline_code_violations(root: Path) -> list[Violation]:
    """Check every tracked Python and Markdown file for double-backtick spans.

    Args:
        root: The root of the git work tree.

    Returns:
        One violation for each offending line, sorted.
    """
    violations = [
        Violation(
            path,
            line,
            RULE,
            "write inline code with single backticks, as Markdown does",
        )
        for path in tracked_files(root, PATTERNS)
        for line in find_double_backticks(
            (root / path).read_text(encoding="utf-8"), markdown=path.suffix == ".md"
        )
    ]
    return sort_violations(violations)
