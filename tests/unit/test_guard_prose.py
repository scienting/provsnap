# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Self-tests for the prose guard and its fixer in `tests/_guards/prose.py`.

Most tests check Markdown text directly. Those that read files build a
synthetic git repository in `tmp_path`, since the guard reads the files
that git tracks.
"""

import shutil
import subprocess
from pathlib import Path, PurePosixPath

import pytest

from _guards.prose import (
    ABBREVIATIONS,
    RULE,
    find_prose_violations,
    find_sentence_breaks,
    fix_prose,
    main,
    markdown_files,
    reflow,
)
from _guards.synthetic import write_tree


def _lines(text: str) -> list[int]:
    return [line for line, _ in find_sentence_breaks(text)]


def _repository(
    root: Path, tracked: dict[str, str], untracked: dict[str, str] | None = None
) -> Path:
    """Write files into a new git repository, and add only the tracked ones."""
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
    return write_tree(root, untracked or {})


@pytest.mark.parametrize(
    ("text", "line"),
    [
        ("One. Two.\n", 1),
        ("One! Two?\n", 1),
        ("One? Two.\n", 1),
        ('It said "one." Two.\n', 1),
        ("(One.) Two.\n", 1),
        ("**One.** Two.\n", 1),
        ("_One._ Two.\n", 1),
        ("One. provsnap starts in lowercase.\n", 1),
        ("One. `code` starts the next one.\n", 1),
        ("One. [A link](a.md) starts the next one.\n", 1),
        ("One. *Emphasis* starts the next one.\n", 1),
        ("[One.](https://example.com/a.b) Two.\n", 1),
        ("Version 3.12. Two.\n", 1),
        ("- One. Two.\n", 1),
        ("1. One. Two.\n", 1),
        ("- Outer.\n  - One. Two.\n", 2),
        ("> One. Two.\n", 1),
        ("> - Outer.\n>\n>   One. Two.\n", 3),
        ("A sentence that wraps\nhere. Two.\n", 2),
        ("- An item that\ncontinues lazily. Two.\n", 2),
        ("Text.\n\n```text\ncode\n```\n\nOne. Two.\n", 7),
    ],
)
def test_a_line_with_two_sentences_fails(text: str, line: int) -> None:
    """A second sentence on a prose line fails, wherever the paragraph sits."""
    assert _lines(text) == [line]


def test_every_offending_line_is_reported_once() -> None:
    """Each line counts once, at the column where its second sentence starts."""
    text = "Fine.\nOne. Two. Three.\n- Four. Five.\n"
    assert find_sentence_breaks(text) == [(2, 6), (3, 9)]


def test_a_sentence_may_wrap() -> None:
    """A sentence over several lines passes; the rule limits sentences per line."""
    assert (
        _lines("One sentence\nthat wraps\nover three lines.\nAnd a second\none.\n")
        == []
    )


@pytest.mark.parametrize(
    "text",
    [
        "```text\nOne. Two.\n```\n",
        "~~~\nOne. Two.\n~~~\n",
        "````md\n```\nOne. Two.\n```\n````\n",
        "- An item:\n\n  ```text\n  One. Two.\n  ```\n",
        "Text.\n\n    One. Two.\n",
        "| One. Two. | Three. |\n| --- | --- |\n| Four. Five. | Six. |\n",
        "Head. Row | Cell\n--- | ---\n",
        "<!--\nSPDX-FileCopyrightText: 2026 Scienting\nOne. Two.\n-->\n",
        "<!-- One. Two. -->\n",
        "<div>\nOne. Two.\n</div>\n",
        "<details>\nOne. Two.\n\n</details>\n",
        "- <!-- One. Two. -->\n",
        "::: provsnap\n    options:\n      members:\n        - One. Two.\n",
        '[label]: https://example.com/a.b "One. Two."\n',
        '[label]: https://example.com/a.b\n  "One. Two."\n',
        "[^note]: One. Two.\n",
        "---\ntitle: One. Two.\n---\n",
        "# One. Two.\n",
        "One. Two.\n===\n",
        "One. Two.\n---\n",
        "***\n",
    ],
)
def test_text_that_is_not_prose_is_skipped(text: str) -> None:
    """Code, tables, HTML, API inserts, definitions, and headings are not prose."""
    assert _lines(text) == []
    assert reflow(text) == text


def test_an_api_insert_does_not_hide_the_prose_after_it() -> None:
    """A `:::` line is one line, not the start of a fence that runs on."""
    assert _lines("::: provsnap\n\nOne. Two.\n") == [3]


@pytest.mark.parametrize("abbreviation", ABBREVIATIONS)
def test_an_allowed_abbreviation_does_not_end_a_sentence(abbreviation: str) -> None:
    """Each abbreviation passes, as written and with a capital first letter."""
    capitalized = abbreviation[0].upper() + abbreviation[1:]
    text = f"See {abbreviation} Two more words.\n{capitalized} Two more words.\n"
    assert _lines(text) == []
    assert reflow(text) == text


def test_the_allow_list_is_short() -> None:
    """The allow-list stays small, and each entry ends with its dot."""
    assert len(ABBREVIATIONS) <= 8
    assert all(abbreviation.endswith(".") for abbreviation in ABBREVIATIONS)


def test_an_abbreviation_must_be_a_whole_word() -> None:
    """`No.` ending a longer word ends a sentence, as a lowercase `no.` does."""
    assert _lines("It is a FooNo. Two.\nThe answer is no. Two.\n") == [1, 2]


@pytest.mark.parametrize(
    "text",
    [
        "Python 3.12 and 3.13 run it.\n",
        "See RFC 3339 section 5.6 and section 2.3.2 for it.\n",
        "Builds carry versions such as 0.1.dev3 and 1.0.0.\n",
        "Wait... it works.\n",
        "Wait… it works.\n",
        "An escaped 1\\. Not a list item.\n",
        "Code such as `one. Two.` holds no sentence.\n",
        "Code such as ``one. `Two`. Three`` holds no sentence.\n",
        '[A link](https://example.com/a.b "One. Two.") has a title.\n',
        "An autolink <https://example.com/One.Two> is one sentence.\n",
        "An HTML tag <a title='One. Two.'>holds</a> one sentence.\n",
        "It reads, e.g., this.\n",
        "It ends here. * A star and a space would start a bullet.\n",
        "Hello, world.\n",
        "Ends with a question?\n",
    ],
)
def test_text_that_is_one_sentence_passes(text: str) -> None:
    """Decimals, versions, ellipses, code, URLs, and block markers are not breaks."""
    assert _lines(text) == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("One. Two.\n", "One.\nTwo.\n"),
        ("One. Two.", "One.\nTwo."),
        ("One\ntwo. Three\nfour.\n", "One two.\nThree four.\n"),
        ("  One. Two.\n", "  One.\nTwo.\n"),
        ("- One. Two.\n", "- One.\n  Two.\n"),
        ("-   One. Two.\n", "-   One.\n    Two.\n"),
        ("10. One. Two.\n", "10. One.\n    Two.\n"),
        ("- Outer.\n  - One. Two.\n", "- Outer.\n  - One.\n    Two.\n"),
        ("- One\ntwo. Three.\n", "- One two.\n  Three.\n"),
        ("- First.\n\n  One. Two.\n", "- First.\n\n  One.\n  Two.\n"),
        ("> One. Two.\n", "> One.\n> Two.\n"),
        (">One. Two.\n", ">One.\n> Two.\n"),
        ("> - One. Two.\n", "> - One.\n>   Two.\n"),
        ("> One\n> two. Three.\n", "> One two.\n> Three.\n"),
        ("**Bold.** Text. More.\n", "**Bold.**\nText.\nMore.\n"),
        ("One.  \nTwo. Three.\n", "One.  \nTwo.\nThree.\n"),
        ("One.\\\nTwo. Three.\n", "One.\\\nTwo.\nThree.\n"),
        ("Run `pixi\nrun check`. Then stop.\n", "Run `pixi run check`.\nThen stop.\n"),
        ("Trailing space. \nNext.  \n", "Trailing space.\nNext.\n"),
        ("It ends here. * Not a bullet.\n", "It ends here. * Not a bullet.\n"),
        ("Text. 1. Two. Three.\n", "Text. 1.\nTwo.\nThree.\n"),
    ],
)
def test_the_fixer_puts_each_sentence_on_its_own_line(text: str, expected: str) -> None:
    """Wrapped lines join; each sentence gets a line, at its container's column."""
    assert reflow(text) == expected


_DOCUMENT = """\
<!--
SPDX-FileCopyrightText: 2026 Scienting
SPDX-License-Identifier: Apache-2.0
-->

# A title. With two sentences

A paragraph that wraps
over lines. It has e.g. an abbreviation, and `code. Like this`. And a
[link](https://example.com/a.b) at the end.

- **A bullet.** Its text.
  - A nested one. With two
    sentences.
  - Lazy
continuation. Here.
1. Ordered. Item.

   ```text
   Code. Code.
   ```

> A quote. With
> two sentences.
> - A quoted item. Here.

| Table. Cell | Cell |
| --- | --- |

    Indented. Code.

Hard break.  \\
Next. Line.
"""


@pytest.mark.parametrize(
    "text",
    [
        _DOCUMENT,
        "One. Two.\n",
        "- One. Two.\n  - Three. Four.\n",
        "> One. Two.\n> > Three. Four.\n",
        "Text. 1. Two. Three.\n",
        "Run `pixi\nrun check`. Then stop.\n",
    ],
)
def test_the_fixer_is_idempotent_and_its_output_passes(text: str) -> None:
    """A second run changes nothing, and the guard finds nothing in the output."""
    once = reflow(text)
    assert reflow(once) == once
    assert find_sentence_breaks(once) == []


@pytest.mark.parametrize(
    "text",
    ["One.\tTwo. Three.\n", "Run `a  \nb`. Two. Three.\n"],
    ids=["tab", "code-span-across-white-space"],
)
def test_some_paragraphs_are_checked_but_not_rewritten(text: str) -> None:
    """A tab, or a code span across a line end beside whitespace, stops the fixer."""
    assert _lines(text) != []
    assert reflow(text) == text


def test_only_tracked_markdown_files_are_read(tmp_path: Path) -> None:
    """Untracked, ignored, and non-Markdown files are not checked."""
    root = _repository(
        tmp_path,
        {
            ".gitignore": "/sandbox/\n",
            "README.md": "Fine.\nOne. Two.\n",
            "docs/guide.md": "- One. Two.\n",
            "docs/notes.txt": "One. Two.\n",
        },
        {"untracked.md": "One. Two.\n", "sandbox/plan.md": "One. Two.\n"},
    )
    assert markdown_files(root) == [
        PurePosixPath("README.md"),
        PurePosixPath("docs/guide.md"),
    ]
    advice = "; put each sentence on its own line, or run `pixi run prose-fmt`"
    assert [str(violation) for violation in find_prose_violations(root)] == [
        (
            f"README.md:2: {RULE}: this line holds more than one sentence, and the"
            f" next one starts at column 6{advice}"
        ),
        (
            f"docs/guide.md:1: {RULE}: this line holds more than one sentence, and"
            f" the next one starts at column 8{advice}"
        ),
    ]


def test_a_directory_outside_git_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a repository to list, the guard fails instead of passing vacuously."""
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    (tmp_path / "plain").mkdir()
    with pytest.raises(RuntimeError, match="git ls-files failed"):
        markdown_files(tmp_path / "plain")


def test_the_fixer_rewrites_tracked_files_in_place(tmp_path: Path) -> None:
    """The fixer changes the files that need it, once, and they then pass."""
    root = _repository(
        tmp_path,
        {"README.md": "One. Two.\n", "docs/fine.md": "Fine.\n"},
        {"untracked.md": "One. Two.\n"},
    )
    assert fix_prose(root) == [PurePosixPath("README.md")]
    assert (root / "README.md").read_text(encoding="utf-8") == "One.\nTwo.\n"
    assert (root / "untracked.md").read_text(encoding="utf-8") == "One. Two.\n"
    assert fix_prose(root) == []
    assert find_prose_violations(root) == []


def test_the_command_reports_what_it_cannot_fix(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`pixi run prose-fmt` lists what it reflowed, and fails on what is left."""
    root = _repository(tmp_path, {"a.md": "One. Two.\n", "b.md": "One.\tTwo.\n"})
    assert main([str(root)]) == 1
    output = capsys.readouterr()
    assert output.out == "reflowed a.md\n"
    assert output.err.startswith(f"b.md:1: {RULE}: ")
    (root / "b.md").write_text("One.\nTwo.\n", encoding="utf-8")
    assert main([str(root)]) == 0
