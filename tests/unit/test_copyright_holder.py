# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Every copyright line in the repository names Scienting as the holder.

A file's own SPDX header, a `REUSE.toml` annotation, and `NOTICE` all name
the holder. Ruff's `CPY001` rule checks the header of a Python file only, so
this test also covers Markdown, TOML, YAML, and the other text files, where a
file copied from an old branch could keep a former holder.
"""

import re
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
"""The repository root."""

HOLDER = "Scienting"
"""The copyright holder."""

_SCANNED_DIRS = (".github", "docs", "src", "tests")
_SKIPPED_PARTS = frozenset({"__pycache__", "_build", ".hypothesis", ".pytest_cache"})

# A copyright line starts a line, after an optional `#` or `<!--`. Python string
# literals that build a header for a test start with a quote, so they never match.
_COPYRIGHT_LINE = re.compile(
    r'^[ \t]*(?:#[ \t]*|<!--[ \t]*)?SPDX-FileCopyrightText(?::|[ \t]*=)[ \t]*"?'
    r'(?P<year>[0-9]{4}) (?P<holder>[^"\n]+?)"?[ \t]*$',
    re.MULTILINE,
)
_NOTICE_LINE = re.compile(
    r"^Copyright (?P<year>[0-9]{4}) (?P<holder>.+?)\.?$", re.MULTILINE
)


def _text_files() -> Iterator[Path]:
    """Yield every text file at the root and under the scanned directories."""
    candidates = [path for path in ROOT.iterdir() if path.is_file()]
    for name in _SCANNED_DIRS:
        candidates.extend(path for path in (ROOT / name).rglob("*") if path.is_file())
    for path in sorted(candidates):
        if _SKIPPED_PARTS.intersection(path.relative_to(ROOT).parts):
            continue
        try:
            path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        yield path


def test_every_copyright_line_names_the_holder() -> None:
    """Each SPDX copyright line names Scienting, and there are many of them."""
    holders: dict[str, str] = {}
    count = 0
    for path in _text_files():
        for match in _COPYRIGHT_LINE.finditer(path.read_text(encoding="utf-8")):
            count += 1
            if match["holder"] != HOLDER:
                holders[str(path.relative_to(ROOT))] = match["holder"]
    assert holders == {}
    # A pattern that silently matched nothing would pass the check above.
    assert count > 100


def test_the_notice_names_the_holder() -> None:
    """`NOTICE` gives the copyright line of the whole work."""
    notice = (ROOT / "NOTICE").read_text(encoding="utf-8")
    assert [match["holder"] for match in _NOTICE_LINE.finditer(notice)] == [HOLDER]


def test_the_pattern_reads_each_form_and_skips_string_literals() -> None:
    """Headers in comments and in TOML match; a quoted test string does not."""
    text = (
        "# SPDX-FileCopyrightText: 2026 Scienting\n"
        "SPDX-FileCopyrightText: 2026 Former Holder\n"
        'SPDX-FileCopyrightText = "2026 Scienting"\n'
        "    'SPDX-FileCopyrightText = \"2026 Example\"\\n'\n"
    )
    found = [match["holder"] for match in _COPYRIGHT_LINE.finditer(text)]
    assert found == ["Scienting", "Former Holder", "Scienting"]
