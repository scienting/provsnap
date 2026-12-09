# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Self-tests for the inline-code guard in `tests/_guards/inline_code.py`."""

import shutil
import subprocess
from pathlib import Path, PurePosixPath

import pytest

from _guards.inline_code import (
    RULE,
    find_double_backticks,
    find_inline_code_violations,
)
from _guards.synthetic import write_tree

_TWO = "`" * 2


@pytest.mark.parametrize(
    "text",
    [
        "Use `code` here.\n",
        f"A span that holds a backtick: {_TWO} `x` {_TWO}.\n",
        "```text\nx\n```\n",
        "Three: ```x``` is not two.\n",
        f"An unclosed {_TWO} pair.\n",
    ],
)
def test_single_backticks_and_backtick_spans_pass(text: str) -> None:
    """Single backticks, spans that need two, and fences are all allowed."""
    assert find_double_backticks(text, markdown=True) == []


def test_a_double_backtick_span_is_found_on_its_line() -> None:
    """Each line with a reStructuredText-style span is reported."""
    text = f"Fine.\nUse {_TWO}code{_TWO} here.\nAnd {_TWO}more{_TWO}.\n"
    assert find_double_backticks(text, markdown=True) == [2, 3]


def test_fenced_code_is_skipped_only_in_markdown() -> None:
    """A fence hides its content in Markdown, but not in Python."""
    text = f"~~~~\n{_TWO}x{_TWO}\n~~~\nstill inside\n~~~~\n{_TWO}y{_TWO}\n"
    assert find_double_backticks(text, markdown=True) == [6]
    assert find_double_backticks(text, markdown=False) == [2, 6]


def test_a_fence_of_the_other_kind_does_not_close_one() -> None:
    """A tilde line inside a backtick fence leaves the fence open."""
    text = f"```\n~~~\n{_TWO}x{_TWO}\n```\n"
    assert find_double_backticks(text, markdown=True) == []


def test_only_tracked_python_and_markdown_files_are_checked(tmp_path: Path) -> None:
    """Untracked files and files of other types are not read."""
    git = shutil.which("git")
    assert git is not None
    span = f"{_TWO}x{_TWO}"
    tracked = {"a.py": f'"""{span}."""\n', "b.md": f"{span}\n", "c.txt": f"{span}\n"}
    write_tree(tmp_path, tracked)
    for arguments in (["init", "--quiet"], ["add", "--", *tracked]):
        # git with fixed arguments, run on files the test wrote.
        subprocess.run(  # noqa: S603 - see the comment above
            [git, "-C", str(tmp_path), *arguments],
            check=True,
            capture_output=True,
            timeout=60,
        )
    write_tree(tmp_path, {"untracked.md": f"{span}\n"})
    violations = find_inline_code_violations(tmp_path)
    assert [(v.path, v.line, v.rule) for v in violations] == [
        (PurePosixPath("a.py"), 1, RULE),
        (PurePosixPath("b.md"), 1, RULE),
    ]
